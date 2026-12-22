"""Tiingo news and end-of-day price connectors for the Tessera research connector kit (ADR 0199).

Optional peer package: it registers ``tiingo_news`` and ``tiingo_eod`` under the
``tessera.research_connectors`` entry-point group and ships no data and no token. ``linking``
is a pure library: a deterministic, point-in-time link from article text to securities.
"""

from ._http import DEFAULT_LICENCE_LABEL, TiingoHttp, TiingoHttpConfig
from ._time import ceil_utc, eod_known_at, news_known_at, parse_vendor_instant
from .eod import EodPolicy, TiingoEodConnector, TiingoEodRequest
from .linking import (
    LINKER_VERSION,
    AliasRow,
    ArticleRow,
    LinkingError,
    NewsLink,
    lexicon_digest,
    link,
    linker_version,
)
from .news import NewsPolicy, TiingoNewsConnector, TiingoNewsRequest

__all__ = [
    "DEFAULT_LICENCE_LABEL",
    "LINKER_VERSION",
    "AliasRow",
    "ArticleRow",
    "EodPolicy",
    "LinkingError",
    "NewsLink",
    "NewsPolicy",
    "TiingoEodConnector",
    "TiingoEodRequest",
    "TiingoHttp",
    "TiingoHttpConfig",
    "TiingoNewsConnector",
    "TiingoNewsRequest",
    "ceil_utc",
    "eod_known_at",
    "lexicon_digest",
    "link",
    "linker_version",
    "news_known_at",
    "parse_vendor_instant",
]
