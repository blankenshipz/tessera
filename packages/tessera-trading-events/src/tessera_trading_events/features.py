"""Counts of filings by form and by 8-K item, and days since the last one, at each ``as_of``.

The feature rows and the audit are separate on purpose. The rows hold only what was knowable at
their ``as_of``, so later input never changes their bytes. The audit describes the whole input,
later rows included, and must not be used as a feature.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from ._common import (
    EventsRefused,
    canonical_bytes,
    digest,
    listed,
    parse_day,
    parse_moment,
    text,
    utc_text,
)
from .forms import FORM_FAMILIES, ITEM_CODES, KIND_FORMS, OTHER, ItemParse, form_kind, parse_items
from .links import EventLink
from .rows import (
    PAGES_FIELD,
    FilingRelease,
    Known,
    Loaded,
    known_filings,
    load,
    release_gaps,
    standing_pages,
)

SCHEMA = "tessera.trading.filing-events.v1"
MAX_WINDOW_DAYS = 36600

# What the page counts say about older pages, from best to worst.
PAGES_READ = 0  # the latest count says all were read, or no count is known (see _pages_unknown)
PAGES_TAIL_UNREAD = 1  # one download, which left some: filings before its oldest row may lack
PAGES_GAP_POSSIBLE = 2  # the latest of several left some: filings between downloads may lack too


def _names(values: Any, allowed: Iterable[str], name: str) -> tuple[str, ...]:
    names = listed(values, name)
    if not all(isinstance(value, str) for value in names) or not set(names) <= set(allowed):
        raise EventsRefused("parameter_invalid", f"{name} must be a list of supported names")
    return tuple(sorted(set(names)))


@dataclass(frozen=True)
class FeatureSpec:
    """What to compute. A window of N days holds filings dated from ``as_of``'s UTC day minus N
    up to that day. ``items`` counts original 8-Ks; ``amended_items`` adds 8-K/As."""

    windows: tuple[int, ...] = (7, 30, 90, 365)
    forms: tuple[str, ...] = FORM_FAMILIES
    items: tuple[str, ...] = ITEM_CODES
    amended_items: bool = False

    def __post_init__(self) -> None:
        windows = listed(self.windows, "windows")
        for days in windows:
            if type(days) is not int or not 1 <= days <= MAX_WINDOW_DAYS:
                raise EventsRefused(
                    "parameter_invalid", f"a window is 1-{MAX_WINDOW_DAYS} whole days"
                )
        object.__setattr__(self, "windows", tuple(sorted(set(windows))))
        object.__setattr__(self, "forms", _names(self.forms, FORM_FAMILIES, "forms"))
        object.__setattr__(self, "items", _names(self.items, ITEM_CODES, "items"))
        if not isinstance(self.amended_items, bool):
            raise EventsRefused("parameter_invalid", "amended_items must be a boolean")

    @property
    def item_kinds(self) -> tuple[str, ...]:
        return ("8-K", "8-K/A") if self.amended_items else ("8-K",)

    def to_json(self) -> dict[str, Any]:
        return {
            "amended_items": self.amended_items,
            "forms": list(self.forms),
            "items": list(self.items),
            "windows": list(self.windows),
        }


@dataclass(frozen=True)
class Coverage:
    """What the caller states about one entity's download, which the rows cannot show.

    ``start`` is the first filing date it is complete from, which settles older pages left
    unread. ``through`` is the time it was complete to (normally the download time). ``forms``
    is the form filter of the download, exactly as passed to the connector: exact EDGAR form
    names, not kinds. A kind is covered only when every form in ``KIND_FORMS[kind]`` was asked
    for. ``None`` leaves a part unstated; for ``forms`` that means no filter."""

    start: str | None = None
    through: str | datetime | None = None
    forms: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if self.start is not None:
            parse_day(self.start, "coverage start")
        if self.through is not None:
            moment = parse_moment(self.through, "coverage through")
            object.__setattr__(self, "through", utc_text(moment))
        if self.forms is not None:
            forms = listed(self.forms, "coverage forms")
            if not all(isinstance(form, str) and form.strip() for form in forms):
                raise EventsRefused("parameter_invalid", "coverage forms must be form names")
            object.__setattr__(self, "forms", tuple(sorted(set(forms))))

    @property
    def covered_kinds(self) -> tuple[str, ...] | None:
        """The kinds whose every exact form was asked for; ``None`` when ``forms`` is unstated.

        Names are compared as written, as the connector's filter does. ``OTHER`` is never
        covered by a filter, because no list of names is all of it."""
        if self.forms is None:
            return None
        asked = set(self.forms)
        return tuple(kind for kind, names in KIND_FORMS.items() if asked.issuperset(names))


@dataclass(frozen=True)
class EventFeatures:
    """``rows``: one per ``as_of`` and entity. ``audit``: counts about the input, kept apart."""

    spec: FeatureSpec
    rows: tuple[dict[str, Any], ...]
    audit: dict[str, Any] = field(repr=False)

    def to_json(self) -> dict[str, Any]:
        return {"rows": list(self.rows), "schema": SCHEMA, "spec": self.spec.to_json()}

    def to_bytes(self) -> bytes:
        """Canonical JSON of the rows and spec, without the audit."""
        return canonical_bytes(self.to_json())

    def digest(self) -> str:
        """The sha256 of :meth:`to_bytes`."""
        return digest(self.to_json())


@dataclass(frozen=True)
class _Filing:
    release: FilingRelease
    kind: str
    age: int  # days from filing date to the as_of's UTC day
    items: ItemParse | None  # on 8-Ks only


def _view(known: Known, as_of: datetime) -> list[_Filing]:
    out = []
    for release in known.filings:
        kind = form_kind(release.form)
        items = None
        if kind in ("8-K", "8-K/A"):
            items = parse_items(release.items, truncated=release.items_truncated)
        # Known but dated after the as_of day (an evening filing dated the next day): age 0.
        age = max(0, (as_of.date() - release.day).days)
        out.append(_Filing(release, kind, age, items))
    return out


class _Row:
    """The features of one entity at one time."""

    def __init__(
        self,
        spec: FeatureSpec,
        as_of: datetime,
        filings: list[_Filing],
        absent: str,
        coverage: Coverage,
        pages: int,
    ) -> None:
        self.as_of, self.filings = as_of, filings
        self.absent, self.coverage, self.pages = absent, coverage, pages
        self.covered_kinds = coverage.covered_kinds
        self.windows = spec.windows
        self.values: dict[str, int | None] = {}
        self.missing: dict[str, str] = {}
        window_gaps = {days: self._window_gap(days) for days in spec.windows}
        for family in spec.forms:
            for kind in (family, f"{family}/A"):
                ages = [f.age for f in filings if f.kind == kind]
                self._add(f"form.{kind}", ages, (kind,), window_gaps, [])
        eights = [f for f in filings if f.items is not None and f.kind in spec.item_kinds]
        unresolved = [f.age for f in eights if f.items.status != "parsed"]
        for code in spec.items:
            ages = [f.age for f in eights if code in f.items.codes]
            self._add(f"item.{code}", ages, spec.item_kinds, window_gaps, unresolved)

    def _gap(self, kinds: tuple[str, ...]) -> str:
        """Why nothing of these kinds can be stated at this time, or ""."""
        if self.absent:
            return self.absent
        if self.covered_kinds is not None and not set(kinds) <= set(self.covered_kinds):
            return "form_not_covered"
        through = self.coverage.through
        if through is not None and parse_moment(through, "coverage through") < self.as_of:
            return "coverage_ends_before_as_of"
        if self.pages == PAGES_GAP_POSSIBLE and self.coverage.start is None:
            return "older_pages_not_read"
        return ""

    def _window_gap(self, days: int) -> str:
        """Why a window this long is not fully covered, or ""."""
        if self.absent:
            return self.absent
        first = self.as_of.date() - timedelta(days=days)
        start = self.coverage.start
        if start is not None:  # the caller's statement also settles pages left unread
            early = first < parse_day(start, "coverage start")
            return "window_before_coverage" if early else ""
        if self.pages != PAGES_READ and first <= self.filings[0].release.day:
            return "older_pages_not_read"
        return ""

    def windows_lost_to(self, pages: int) -> int:
        """Windows not missing now that this worse state of the pages would make missing."""
        if pages <= self.pages or self._gap(()) or self.coverage.start is not None:
            return 0
        reach = (self.as_of.date() - self.filings[0].release.day).days
        past_rows = sum(days >= reach for days in self.windows)
        if pages == PAGES_TAIL_UNREAD:
            return past_rows
        return len(self.windows) - (past_rows if self.pages == PAGES_TAIL_UNREAD else 0)

    def _before_start(self, age: int) -> bool:
        """Whether a filing this old is dated before the stated start of the coverage."""
        start = self.coverage.start
        if start is None:
            return False
        return age > max(0, (self.as_of.date() - parse_day(start, "coverage start")).days)

    def _add(
        self,
        name: str,
        ages: list[int],
        kinds: tuple[str, ...],
        window_gaps: Mapping[int, str],
        unresolved: list[int],
    ) -> None:
        gap = self._gap(kinds)
        for days, window_gap in window_gaps.items():
            reason = gap or window_gap
            if not reason and any(age <= days for age in unresolved):
                reason = "items_unresolved"
            count = sum(age <= days for age in ages)
            self._set(f"{name}.count_{days}d", count, reason)
        last = min(ages, default=None)
        if not gap and any(last is None or age < last for age in unresolved):
            gap = "items_unresolved"
        if not gap and last is None:
            gap = "no_prior_filing_known"
        if not gap and self._before_start(last):  # a later one may lie between it and the start
            gap = "last_filing_before_coverage"
        self._set(f"{name}.days_since", last, gap)

    def _set(self, name: str, value: int | None, reason: str) -> None:
        self.values[name] = None if reason else value
        if reason:
            self.missing[name] = reason


def _pages_state(loaded: Loaded, entity: str, as_of: datetime | None) -> int:
    """What the page counts known at ``as_of`` (or at any time) say; the latest standing one
    decides."""
    rows = loaded.pages.get(entity, ())
    standing = standing_pages(rows, as_of)
    if not standing or standing[-1].complete:
        return PAGES_READ
    # A withdrawn count says nothing about pages, but its download did happen: it still counts here.
    downloads = {
        (p.key, p.known, p.release, p.complete)
        for p in rows
        if not p.retracted and (as_of is None or p.known <= as_of)
    }
    return PAGES_GAP_POSSIBLE if len(downloads) > 1 else PAGES_TAIL_UNREAD


def _pages_unknown(loaded: Loaded, entity: str, coverage: Mapping[str, Coverage]) -> bool:
    """Whether an issuer has filing rows, but neither a page count nor a stated start says how
    far back they are complete. Its features are computed as if every page had been read."""
    return (
        entity in loaded.releases
        and not standing_pages(loaded.pages.get(entity, ()))
        and coverage.get(entity, Coverage()).start is None
    )


def _pages_state_later(loaded: Loaded, entity: str, as_of: datetime) -> int:
    """What the whole input says about filings up to ``as_of``. A gap opens only after a
    download, so with none known by then only filings before the oldest row may lack."""
    state = _pages_state(loaded, entity, None)
    downloaded = any(p.known <= as_of and not p.retracted for p in loaded.pages.get(entity, ()))
    return state if downloaded else min(state, PAGES_TAIL_UNREAD)


def _moments(as_of: Any, spec: FeatureSpec) -> list[datetime]:
    times = [as_of] if isinstance(as_of, str | datetime) else listed(as_of, "as_of")
    moments = sorted({parse_moment(value, "as_of") for value in times})
    if not moments:
        raise EventsRefused("parameter_invalid", "at least one as_of is needed")
    if moments[0].toordinal() <= max(spec.windows, default=0):
        raise EventsRefused("parameter_invalid", "as_of is too early for the longest window")
    return moments


def _links(links: Any) -> dict[str, list[EventLink]]:
    given = () if links is None else listed(links, "links")
    if not all(isinstance(link, EventLink) for link in given):
        raise EventsRefused("parameter_invalid", "links must be a list of EventLink")
    by_entity: dict[str, list[EventLink]] = {}
    for link in sorted(set(given)):
        by_entity.setdefault(link.entity, []).append(link)
    return by_entity


def _attach(
    links: list[EventLink], filings: list[_Filing], longest: int, as_of: datetime, audit: Counter
) -> list[dict[str, Any]]:
    out = []
    for link in links:
        if link.known > as_of:
            audit["not_yet_known"] += 1
            continue
        if link.accession:
            matched = [f for f in filings if f.release.accession == link.accession]
        else:
            matched = [f for f in filings if f.release.filed == link.filed]
        if not matched:
            audit["unmatched"] += 1
        elif recent := [f.release.accession for f in matched if f.age <= longest]:
            audit["attached"] += 1
            out.append(link.to_json(recent))
        else:
            audit["outside_windows"] += 1
    return out


def _universe(entities: Iterable[str] | None) -> list[str] | None:
    if entities is None:
        return None
    return sorted({text(entity, "entity") for entity in listed(entities, "entities")})


def _coverage(stated: Any, universe: list[str] | None) -> dict[str, Coverage]:
    if stated is None:
        return {}
    if not isinstance(stated, Mapping):
        raise EventsRefused("parameter_invalid", "coverage must map entity names to Coverage")
    for entity, value in stated.items():
        if not isinstance(entity, str) or not isinstance(value, Coverage):
            raise EventsRefused("parameter_invalid", "coverage must map entity names to Coverage")
    unknown = [] if universe is None else sorted(set(stated) - set(universe))
    if unknown:
        raise EventsRefused("parameter_invalid", f"coverage names {unknown[0]!r}, not in entities")
    return dict(stated)


def _refuse_gaps(
    loaded: Loaded,
    entities: Iterable[str],
    coverage: Mapping[str, Coverage],
    releases: bool,
    pages: bool,
) -> None:
    """The opt-in strict checks, over the whole input: what was learned later counts too."""
    for entity in entities:
        if releases and (gaps := release_gaps(loaded.releases.get(entity, ()))):
            raise EventsRefused(
                "release_gap",
                f"{gaps[0]['accession']} ({gaps[0]['filed']}) lacks an earlier release; "
                'pass a cut taken with mode="vintages"',
            )
        unstated = coverage.get(entity, Coverage()).start is None
        if pages and unstated and _pages_state(loaded, entity, None) != PAGES_READ:
            raise EventsRefused(
                "pages_unread", f"{entity} has unread older pages and no Coverage.start"
            )
        if pages and _pages_unknown(loaded, entity, coverage):
            raise EventsRefused(
                "pages_unknown",
                f"{entity} has filings but no page count and no Coverage.start; "
                f"include the {PAGES_FIELD} rows or state the start",
            )


def build_event_features(
    rows: Iterable[Any],
    as_of: str | datetime | Iterable[str | datetime],
    *,
    entities: Iterable[str] | None = None,
    spec: FeatureSpec | None = None,
    coverage: Mapping[str, Coverage] | None = None,
    links: Iterable[EventLink] | None = None,
    strict_releases: bool = False,
    strict_pages: bool = False,
) -> EventFeatures:
    """Filing event features at one or more times.

    ``rows`` are dated rows (JSON mappings or row objects), connector observations or
    ``FilingRelease`` records, in any order. ``entities`` is the universe, and every one of them
    gets a row at every time. Without it, each time has the entities with a filing row known
    then, so an entity first seen later is not revealed earlier.

    ``strict_releases`` refuses input that lacks an earlier release of a filing, and
    ``strict_pages`` refuses an entity without ``Coverage.start`` whose older pages are unread or
    whose filings come with no page count. Without them the audit reports all of these.
    Passing ``strict_releases`` does not prove that a cut holds every release: check that the cut
    manifest's ``mode`` is ``vintages``."""
    spec = FeatureSpec() if spec is None else spec
    if not isinstance(spec, FeatureSpec):
        raise EventsRefused("parameter_invalid", "spec must be a FeatureSpec")
    if not isinstance(strict_releases, bool) or not isinstance(strict_pages, bool):
        raise EventsRefused("parameter_invalid", "strict_releases and strict_pages are booleans")
    moments = _moments(as_of, spec)
    universe = _universe(entities)
    coverage = _coverage(coverage, universe)
    by_entity = _links(links)
    loaded = load(rows)
    candidates = sorted(loaded.releases) if universe is None else universe
    _refuse_gaps(loaded, candidates, coverage, strict_releases, strict_pages)

    out: list[dict[str, Any]] = []
    audits = []
    for moment in moments:
        totals: Counter[str] = Counter(
            filings_not_yet_known=0,
            filings_retracted=0,
            filings_used=0,
            releases_not_yet_known=0,
            releases_superseded=0,
        )
        kinds: Counter[str] = Counter()
        unmapped: Counter[str] = Counter()
        items: Counter[str] = Counter(parsed=0, missing=0, malformed=0, unknown=0)
        reasons: Counter[str] = Counter()
        link_counts: Counter[str] = Counter(
            attached=0, not_yet_known=0, outside_windows=0, unmatched=0
        )
        issues: list[dict[str, Any]] = []
        covered: list[str] = []
        absent_entities: dict[str, str] = {}
        gaps: list[dict[str, Any]] = []
        unread_later: list[str] = []
        windows_unread_later = 0
        for entity in candidates:
            gaps += release_gaps(loaded.releases.get(entity, ()), moment)
            known = known_filings(loaded.releases.get(entity, ()), moment)
            totals["filings_used"] += len(known.filings)
            totals["filings_retracted"] += known.retracted
            totals["filings_not_yet_known"] += known.not_yet_known_filings
            totals["releases_not_yet_known"] += known.not_yet_known_releases
            totals["releases_superseded"] += known.superseded
            if universe is None and not known.filings and not known.retracted:
                absent_entities[entity] = "no_known_filings"
                continue
            absent = ""
            if not known.filings:
                absent = "all_filings_retracted" if known.retracted else "no_known_filings"
                absent_entities[entity] = absent
            else:
                covered.append(entity)
            filings = _view(known, moment)
            for filing in filings:
                kinds[filing.kind] += 1
                if filing.kind.startswith(OTHER):
                    unmapped[filing.release.form] += 1
                if filing.items is None:
                    continue
                items[filing.items.status] += 1
                if filing.items.reason:
                    issues.append(
                        {
                            "accession": filing.release.accession,
                            "entity": entity,
                            "malformed": list(filing.items.malformed),
                            "reason": filing.items.reason,
                            "status": filing.items.status,
                            "unknown": list(filing.items.unknown),
                        }
                    )
            row = _Row(
                spec,
                moment,
                filings,
                absent,
                coverage.get(entity, Coverage()),
                _pages_state(loaded, entity, moment),
            )
            if lost := row.windows_lost_to(_pages_state_later(loaded, entity, moment)):
                unread_later.append(entity)
                windows_unread_later += lost
            reasons.update(row.missing.values())
            record: dict[str, Any] = {
                "as_of": utc_text(moment),
                "entity": entity,
                "features": row.values,
                "missing": row.missing,
                "reason": absent,
                "status": "missing" if absent else "covered",
            }
            if links is not None:
                longest = max(spec.windows, default=0)
                attached = _attach(by_entity.get(entity, []), filings, longest, moment, link_counts)
                record["links"] = attached
            out.append(record)
        audit: dict[str, Any] = {
            "as_of": utc_text(moment),
            **dict(totals),
            "filings_by_form": dict(kinds),
            "filings_with_release_gaps": gaps,
            "forms_unmapped": dict(unmapped),
            "item_issues": issues,
            "items_8k": {f"items_{status}": n for status, n in items.items()},
            "issuers_covered": covered,
            "issuers_missing": absent_entities,
            "issuers_with_pages_unread_later": unread_later,
            "missing_features": dict(reasons),
            "windows_with_pages_unread_later": windows_unread_later,
        }
        if links is not None:
            total = sum(map(len, by_entity.values()))
            rest = total - sum(link_counts.values())
            audit["links"] = {**link_counts, "entity_without_row": rest}
        audits.append(audit)

    outside = [] if universe is None else sorted(set(loaded.releases) - set(universe))
    return EventFeatures(
        spec=spec,
        rows=tuple(out),
        audit={
            "as_of": audits,
            "input": {
                "coverage_unmatched": sorted(set(coverage) - set(candidates)),
                "duplicate_rows": loaded.duplicates,
                "filing_releases": sum(map(len, loaded.releases.values())),
                "filings_with_release_gaps": [
                    gap
                    for entity in candidates
                    for gap in release_gaps(loaded.releases.get(entity, ()))
                ],
                "ignored_by_field": dict(loaded.ignored),
                "ignored_rows": sum(loaded.ignored.values()),
                "issuers_outside_universe": outside,
                "issuers_with_pages_unknown": [
                    e for e in candidates if _pages_unknown(loaded, e, coverage)
                ],
                "issuers_with_unread_pages": [
                    e for e in sorted(loaded.pages) if _pages_state(loaded, e, None) != PAGES_READ
                ],
                "pages_rows": loaded.pages_rows,
                "rows": loaded.rows,
            },
        },
    )
