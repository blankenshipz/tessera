"""Deterministic entity linking for news text: a pure library with no network and no model.

``link(articles, aliases, decision_time)`` matches dated alias rows against the ``news.title``
and ``news.description`` of articles known at ``decision_time``. A link is known at the later of
the article text it matched and the alias row it used, so neither a future article nor a future
alias can produce one. ``news.digest`` rows are accepted and checked, but hold a hash, so they
match nothing.

The alias table is the lexicon. It is dated rows itself and must be point-in-time: lifecycle
file names, or EDGAR filer names by filing date. A vendor's symbol history is known only at its
download. ``linker_version`` holds the code version and ``lexicon_digest`` of the whole table,
so a plan can pin both. Tiingo's own tags (``news.tickers``, ``news.tags``, ``news.mention``)
are never read.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, TypedDict

from tessera_control.dated_rows import DatedRowError, format_utc, parse_utc

__all__ = [
    "LINKER_VERSION",
    "AliasRow",
    "ArticleRow",
    "LinkingError",
    "NewsLink",
    "lexicon_digest",
    "link",
    "linker_version",
]

LINKER_VERSION = "tessera-news-linker-v1"
TITLE, DESCRIPTION, DIGEST = "news.title", "news.description", "news.digest"
ARTICLE_FIELDS = (TITLE, DESCRIPTION, DIGEST)
TITLE_SCORE = 1.0
DESCRIPTION_SCORE = 0.5
_TOKEN = re.compile(r"\w+")


class LinkingError(ValueError):
    """A malformed article or alias row."""


@dataclass(frozen=True)
class ArticleRow:
    """One release of one text field of an article (a dated row has these attributes too)."""

    entity: str
    field: str
    value: str | None
    known_at: str
    retracted: bool = False


@dataclass(frozen=True)
class AliasRow:
    """``alias`` names ``security_entity`` from ``known_at`` on. A later row for the same pair
    with ``active=False`` withdraws it. ``case_sensitive`` suits an all-capitals ticker that is
    also a word. ``weight`` in (0, 1] scales the score."""

    alias: str
    security_entity: str
    known_at: str
    active: bool = True
    case_sensitive: bool = False
    weight: float = 1.0


class NewsLink(TypedDict):
    article_entity: str
    security_entity: str
    known_at: str
    score: float
    linker_version: str


def _read(item: Any, name: str, default: Any = None) -> Any:
    if isinstance(item, Mapping):
        return item.get(name, default)
    return getattr(item, name, default)


def _instant(value: Any, name: str) -> datetime:
    try:
        return parse_utc(value, name=name)
    except (DatedRowError, TypeError, ValueError, AttributeError) as error:
        raise LinkingError(f"{name} is not a UTC instant: {error}") from None


def _alias(item: Any) -> AliasRow:
    row = AliasRow(
        alias=_read(item, "alias"),
        security_entity=_read(item, "security_entity"),
        known_at=_read(item, "known_at"),
        active=_read(item, "active", True),
        case_sensitive=_read(item, "case_sensitive", False),
        weight=_read(item, "weight", 1.0),
    )
    if not isinstance(row.alias, str) or not _tokens(row.alias, True):
        raise LinkingError("an alias must hold at least one word")
    if not isinstance(row.security_entity, str) or not row.security_entity:
        raise LinkingError("an alias needs a security_entity")
    if not isinstance(row.active, bool) or not isinstance(row.case_sensitive, bool):
        raise LinkingError("an alias's active and case_sensitive must be true or false")
    weight = row.weight
    if isinstance(weight, bool) or not isinstance(weight, int | float):
        raise LinkingError("an alias weight must be a number")
    if not math.isfinite(weight) or not 0 < weight <= 1:
        raise LinkingError("an alias weight must be above 0 and at most 1")
    _instant(row.known_at, "alias known_at")
    return row


def _alias_key(row: AliasRow) -> tuple[Any, ...]:
    known = format_utc(_instant(row.known_at, "alias known_at"))
    return (
        row.alias,
        row.security_entity,
        known,
        row.active,
        row.case_sensitive,
        float(row.weight),
    )


def lexicon_digest(aliases: Iterable[Any]) -> str:
    """sha256 of the alias table as canonical JSON: row order and duplicates do not matter."""
    rows = [list(key) for key in sorted({_alias_key(_alias(item)) for item in aliases})]
    body = json.dumps(rows, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def linker_version(aliases: Iterable[Any]) -> str:
    """``<code version>@<lexicon digest>``: what every link carries."""
    return f"{LINKER_VERSION}@{lexicon_digest(aliases)}"


def _tokens(text: str, case_sensitive: bool) -> tuple[str, ...]:
    text = unicodedata.normalize("NFKC", text)
    return tuple(_TOKEN.findall(text if case_sensitive else text.casefold()))


def _contains(text: tuple[str, ...], phrase: tuple[str, ...]) -> bool:
    width = len(phrase)
    return any(text[i : i + width] == phrase for i in range(len(text) - width + 1))


def link(
    articles: Iterable[Any], aliases: Iterable[Any], decision_time: str | datetime
) -> list[NewsLink]:
    """Links knowable at ``decision_time``, one per article and security, sorted.

    ``articles`` are ``ArticleRow``s, dated rows or mappings with ``entity``, ``field``,
    ``value`` and ``known_at``; other fields are ignored. For each article field and each alias
    the latest release known by then is used. An alias matches as a run of whole words. The
    score is the best of title (1.0) and description (0.5) times the alias weight; on a tie the
    earliest-known evidence gives the ``known_at``."""
    if not isinstance(decision_time, datetime):
        decision_time = _instant(decision_time, "decision_time")
    elif decision_time.tzinfo is None:
        raise LinkingError("decision_time must carry a time zone")
    lexicon = [_alias(item) for item in aliases]
    version = linker_version(lexicon)

    # The latest visible release of each (alias, security). Two conflicting rows known at one
    # instant are refused: the outcome would depend on their order.
    active: dict[tuple[str, str], tuple[datetime, AliasRow]] = {}
    for row in sorted(lexicon, key=_alias_key):
        known = _instant(row.known_at, "alias known_at")
        if known > decision_time:
            continue
        key = (row.alias, row.security_entity)
        prior = active.get(key)
        if prior is not None and prior[0] == known and _alias_key(prior[1]) != _alias_key(row):
            raise LinkingError(f"alias {row.alias!r} has two different rows at {row.known_at}")
        active[key] = (known, row)

    texts: dict[tuple[str, str], tuple[datetime, str | None]] = {}
    for item in articles:
        field_name = _read(item, "field")
        if field_name not in ARTICLE_FIELDS:
            continue
        entity, value = _read(item, "entity"), _read(item, "value")
        if not isinstance(entity, str) or not entity:
            raise LinkingError("an article row needs an entity")
        known = _instant(_read(item, "known_at"), "article known_at")
        retracted = bool(_read(item, "retracted", False))
        if not retracted and not isinstance(value, str):
            raise LinkingError(f"{entity} {field_name} is not text")
        if known > decision_time or field_name == DIGEST:
            continue
        key = (entity, field_name)
        prior_text = texts.get(key)
        text = None if retracted else value
        if prior_text is not None and prior_text[0] == known and prior_text[1] != text:
            raise LinkingError(f"{entity} {field_name} has two different values at one time")
        if prior_text is None or known > prior_text[0]:
            texts[key] = (known, text)

    phrases = [
        (known, row, _tokens(row.alias, row.case_sensitive))
        for known, row in active.values()
        if row.active
    ]
    best: dict[tuple[str, str], tuple[float, datetime]] = {}
    for (entity, field_name), (text_known, text) in texts.items():
        if text is None:
            continue
        folded, exact = _tokens(text, False), _tokens(text, True)
        base = TITLE_SCORE if field_name == TITLE else DESCRIPTION_SCORE
        for alias_known, row, phrase in phrases:
            if not _contains(exact if row.case_sensitive else folded, phrase):
                continue
            found = (base * float(row.weight), max(text_known, alias_known))
            pair = (entity, row.security_entity)
            held = best.get(pair)
            if held is None or (-found[0], found[1]) < (-held[0], held[1]):
                best[pair] = found
    return [
        NewsLink(
            article_entity=entity,
            security_entity=security,
            known_at=format_utc(known),
            score=score,
            linker_version=version,
        )
        for (entity, security), (score, known) in sorted(best.items())
    ]
