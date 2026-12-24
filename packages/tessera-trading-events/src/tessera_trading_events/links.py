"""Optional links from outside sources, such as a news feed, to filings.

This package fetches nothing and knows no vendor. A caller that has such data turns each item
into an ``EventLink`` and passes them as ``links=``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ._common import EventsRefused, parse_day, parse_utc, text, utc_text


@dataclass(frozen=True, order=True)
class EventLink:
    """One outside item about ``entity``, attached by ``accession`` or by ``filed`` (the filing
    date, ``YYYY-MM-DD``): exactly one of them. ``known_at`` is when the *link* was knowable.
    ``ref`` is the caller's own identifier and is copied through unread."""

    entity: str
    kind: str
    ref: str
    known_at: str
    accession: str = ""
    filed: str = ""
    known: datetime = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        text(self.entity, "link entity")
        for name in ("kind", "ref"):
            text(getattr(self, name), f"link {name}", "link_malformed")
        if not isinstance(self.accession, str) or not isinstance(self.filed, str):
            raise EventsRefused("link_malformed", "a link's accession and filing date are text")
        if bool(self.accession) == bool(self.filed):
            raise EventsRefused("link_malformed", "a link names an accession or a filing date")
        if self.accession:
            text(self.accession, "link accession", "link_malformed")
        else:
            parse_day(self.filed, "link filed")
        known = parse_utc(self.known_at, "link known_at")
        object.__setattr__(self, "known", known)
        object.__setattr__(self, "known_at", utc_text(known))

    def to_json(self, accessions: list[str]) -> dict[str, Any]:
        return {
            "accessions": accessions,
            "kind": self.kind,
            "known_at": self.known_at,
            "matched_by": "accession" if self.accession else "filed",
            "ref": self.ref,
        }
