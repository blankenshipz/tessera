"""Tiingo News API connector (``GET /tiingo/news``).

Each article becomes a few dated rows keyed by its Tiingo ``id``. ``known_at`` is the later of
``publishedDate`` and ``crawlDate`` plus the policy lag (or the download time when only
``publishedDate`` is valid). It never depends on the download time otherwise, so an article
whose ``known_at`` is still in the future is skipped this run, not capped. Ticker and tag rows
come from Tiingo's tagging, whose timing is undocumented: by default they are known at the
article's ``known_at`` only when the article was downloaded soon after it was known, otherwise
at the download time (and so is every row of such an article selected by a ticker or tag
filter, because its presence in the result is itself the tag).

Every row also names its ``custody``: how far its ``known_at`` can be trusted for a
point-in-time test. It restates the tagging decision and never changes a ``known_at``.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Annotated, Any, ClassVar, Literal
from urllib.parse import parse_qs, urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from tessera_control.connector_kit import (
    Connector,
    ConnectorError,
    ConnectorLimits,
    FetchContext,
    Observation,
    RawPayload,
)
from tessera_control.dated_rows import (
    MAX_ATTRIBUTE_TEXT,
    MAX_VALUE_TEXT,
    format_utc,
    parse_utc,
)

from ._http import (
    DEFAULT_LICENCE_LABEL,
    TiingoHttp,
    TiingoHttpConfig,
    check_choice,
    check_int,
    licence_label_of,
    operator_options,
)
from ._time import ingest_window, news_known_at, parse_vendor_instant

__all__ = [
    "CUSTODY_FILTER_BACKFILL",
    "CUSTODY_PIT_CLEAN",
    "CUSTODY_TAG_BACKFILL",
    "CUSTODY_VENDOR_ASSERTED",
    "NewsPolicy",
    "TiingoNewsConnector",
    "TiingoNewsRequest",
]

NEWS_PATH = "/tiingo/news"
MAX_TICKERS_PER_CALL = 25
# The ``custody`` attribute of every row.
CUSTODY_PIT_CLEAN = "pit_clean"  # known_at follows the article's own timestamps, or download
CUSTODY_TAG_BACKFILL = "tag_backfill"  # a stale article's tags, known only at download
CUSTODY_FILTER_BACKFILL = "filter_backfill"  # a stale article selected by today's tags
CUSTODY_VENDOR_ASSERTED = "vendor_asserted"  # the trust_vendor policy: nothing checked
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
# Row text keeps newlines and tabs; every other C0 character and DEL becomes a space.
_UNSAFE_TEXT = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_MENTION = re.compile(r"^[A-Z0-9][A-Z0-9\-]{0,31}$")

Ticker = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9\-]{0,31}$")]
Domain = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9.\-]{0,127}$")]
Tag = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9 _\-]{0,63}$")]


class TiingoNewsRequest(BaseModel):
    """The public ingest request. Article dates come from the ingest window."""

    model_config = ConfigDict(extra="forbid", strict=True)

    tickers: list[Ticker] = Field(default_factory=list, max_length=100)
    sources: list[Domain] = Field(default_factory=list, max_length=20)
    tags: list[Tag] = Field(default_factory=list, max_length=20)
    firehose: bool = False  # must be True when all three lists are empty
    include_description: bool = True

    @model_validator(mode="after")
    def _filtered_or_firehose(self) -> TiingoNewsRequest:
        if not (self.tickers or self.sources or self.tags) and not self.firehose:
            raise ValueError("an unfiltered news request must set firehose")
        return self


@dataclass(frozen=True)
class NewsPolicy:
    timestamp_errors: Literal["fallback", "halt"] = "fallback"
    tagging_basis: Literal["strict", "trust_vendor"] = "strict"
    tagging_fresh_seconds: int = 86_400
    known_at_lag_seconds: int = 0
    page_limit: int = 1000  # [verify] documented maximum
    chunk_days: int = 1
    max_pages_per_chunk: int = 50
    confirm_short_pages: bool = True  # [verify] off only once Tiingo honours page_limit

    def __post_init__(self) -> None:
        check_choice("timestamp_errors", self.timestamp_errors, ("fallback", "halt"))
        check_choice("tagging_basis", self.tagging_basis, ("strict", "trust_vendor"))
        check_int("tagging_fresh_seconds", self.tagging_fresh_seconds, 0, 366 * 86_400)
        check_int("known_at_lag_seconds", self.known_at_lag_seconds, 0, 86_400)
        check_int("page_limit", self.page_limit, 1, 1000)
        check_int("chunk_days", self.chunk_days, 1, 7)
        check_int("max_pages_per_chunk", self.max_pages_per_chunk, 1, 1000)
        if not isinstance(self.confirm_short_pages, bool):
            raise ConnectorError("Tiingo setting confirm_short_pages must be true or false")


class TiingoNewsConnector(Connector):
    connector_id = "tiingo.news"
    connector_version = "1"
    licence_label = DEFAULT_LICENCE_LABEL
    known_at_basis = "source"
    request_model = TiingoNewsRequest
    secret_names: ClassVar[tuple[str, ...]] = ("api_key",)
    limits = ConnectorLimits(max_runs_per_day=4, max_window_days=93, cost_cents_per_run=0)

    @classmethod
    def from_operator(cls, settings: Mapping[str, Any], secrets: Mapping[str, str]):
        http, policy, label = operator_options(settings, NewsPolicy)
        return cls(
            api_key=secrets.get("api_key", ""), http=http, policy=policy, licence_label=label
        )

    def __init__(
        self,
        *,
        api_key: str,
        http: TiingoHttpConfig | None = None,
        policy: NewsPolicy | None = None,
        licence_label: str = DEFAULT_LICENCE_LABEL,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self._http = TiingoHttp(
            api_key=api_key, config=http, client=client, sleep=sleep, monotonic=monotonic
        )
        self.policy = policy if policy is not None else NewsPolicy()
        if not isinstance(self.policy, NewsPolicy):
            raise ConnectorError("the Tiingo news policy is invalid")
        self.licence_label = licence_label_of({"licence_label": licence_label})

    def __repr__(self) -> str:  # never show the token
        return f"TiingoNewsConnector(base_url={self._http.config.base_url!r})"

    @property
    def vendor_responses(self) -> int:
        return self._http.responses

    def public_config(self) -> Mapping[str, Any]:
        return {
            "endpoint": "tiingo/news",
            **self._http.config.public(),
            **dataclasses.asdict(self.policy),
        }

    # -- fetch -------------------------------------------------------------------------

    def fetch(self, request: Mapping[str, Any], context: FetchContext) -> Iterable[RawPayload]:
        try:
            parsed = TiingoNewsRequest.model_validate(
                {k: v for k, v in request.items() if k != "window"}
            )
        except ValueError:
            raise ConnectorError("the Tiingo news request is invalid") from None
        start, end = ingest_window(request)
        tickers = list(dict.fromkeys(t.lower() for t in parsed.tickers))
        batches = [
            tickers[i : i + MAX_TICKERS_PER_CALL]
            for i in range(0, len(tickers), MAX_TICKERS_PER_CALL)
        ] or [[]]
        common: dict[str, str] = {"sortBy": "crawlDate", "limit": str(self.policy.page_limit)}
        if parsed.sources:
            common["source"] = ",".join(sorted(set(parsed.sources)))
        if parsed.tags:
            common["tags"] = ",".join(sorted(set(parsed.tags)))
        slices = []
        for batch in batches:
            for chunk_start, chunk_end in _chunks(start, end, self.policy.chunk_days):
                params = dict(common, startDate=chunk_start, endDate=chunk_end)
                if batch:
                    params["tickers"] = ",".join(batch)
                fragment = {
                    "desc": "1" if parsed.include_description else "0",
                    "end": chunk_end,
                    "start": chunk_start,
                }
                slices.append((params, fragment))
        # Every offset this run could send is below pages * limit, so that offset bounds length.
        widest = str(self.policy.max_pages_per_chunk * self.policy.page_limit)
        self._http.preflight(
            len(slices),
            (
                self._http.reference(NEWS_PATH, dict(params, offset=widest), fragment)
                for params, fragment in slices
            ),
        )
        with self._http.session() as client:
            for params, fragment in slices:
                yield from self._pages(client, params, fragment, context)

    def _pages(self, client, params, fragment, context) -> Iterable[RawPayload]:
        limit = self.policy.page_limit
        for page in range(self.policy.max_pages_per_chunk):
            offset = page * limit
            rows = yield from self._page(client, params, fragment, context, offset)
            if rows > limit:
                raise ConnectorError(
                    "Tiingo returned more news articles than the page limit; paging is unsafe"
                )
            if rows < limit:
                if rows and self.policy.confirm_short_pages:
                    # A server that silently clamps ``limit`` would look like a last page: one
                    # more request right after it must be empty, or the ingest halts.
                    if (yield from self._page(client, params, fragment, context, offset + rows)):
                        raise ConnectorError(
                            "Tiingo returned more news after a short page: it limits the page "
                            "size below page_limit, so paging is unsafe; lower page_limit"
                        )
                return
        raise ConnectorError(
            f"Tiingo news has more than {self.policy.max_pages_per_chunk} pages for one "
            "chunk; narrow the request"
        )

    def _page(self, client, params, fragment, context, offset: int):
        """Fetch one page, yield its payload, and return its article count."""
        query = dict(params, offset=str(offset))
        content = self._http.get(client, NEWS_PATH, query)
        yield RawPayload(
            reference=self._http.reference(NEWS_PATH, query, fragment),
            content=content,
            retrieved_at=context.now(),
            media_type="application/json",
        )
        return len(_articles(content))

    # -- normalize ---------------------------------------------------------------------

    def normalize(self, payload: RawPayload) -> Iterable[Observation]:
        parts = urlsplit(payload.reference)
        include_description = _fragment(payload.reference).get("desc", "1") == "1"
        query = parse_qs(parts.query, keep_blank_values=True)
        # A ticker or tag filter selects articles by Tiingo's *current* tagging.
        filtered = bool(query.get("tickers") or query.get("tags"))
        for item in _articles(payload.content):
            yield from self._article(item, payload.retrieved_at, include_description, filtered)

    def _article(
        self, item: Any, retrieved_at: str, include_description: bool, filtered: bool = False
    ):
        if not isinstance(item, dict):
            raise ConnectorError("a Tiingo news article is not an object")
        article_id = item.get("id")
        if not isinstance(article_id, int) or isinstance(article_id, bool):
            raise ConnectorError("a Tiingo news article id is not an integer")
        title = item.get("title")
        if not isinstance(title, str):
            raise ConnectorError("a Tiingo news article title is not text")
        description = _optional_text(item, "description")
        source = _optional_text(item, "source")
        url = _optional_text(item, "url")
        # Article text never halts the batch: row values keep newlines and tabs, attribute
        # values lose control characters, and list elements holding one are dropped. The
        # ``news.digest`` row and raw custody keep the exact vendor text.
        tickers = [t for t in _text_list(item, "tickers") if not _CONTROL.search(t)]
        tags = [t for t in _text_list(item, "tags") if not _CONTROL.search(t)]
        raw_published, raw_crawled = item.get("publishedDate"), item.get("crawlDate")
        published, crawled = parse_vendor_instant(raw_published), parse_vendor_instant(raw_crawled)
        if self.policy.timestamp_errors == "halt" and (
            (raw_published is not None and published is None)
            or (raw_crawled is not None and crawled is None)
        ):
            raise ConnectorError("a Tiingo news article has a malformed timestamp")
        event = crawled if crawled is not None else published
        if event is None:
            raise ConnectorError(
                "a Tiingo news article has neither a valid publishedDate nor crawlDate"
            )
        event_time = format_utc(event)
        known_at, basis = news_known_at(
            raw_published,
            raw_crawled,
            retrieved_at,
            lag_seconds=self.policy.known_at_lag_seconds,
        )
        if parse_utc(known_at, name="known_at") > parse_utc(retrieved_at, name="retrieved_at"):
            return  # not yet known when downloaded: an overlapping later run stores it
        tagged_at, tagging = self._tagging_known_at(known_at, retrieved_at)
        if filtered and tagging == "retrieved_stale_article":
            # The article is in this result only because Tiingo tags it now: every row is
            # known at download, not just the tag rows.
            known_at, basis = retrieved_at, "retrieved_filtered_stale_article"
        custody, tag_custody = _custody(tagging, filtered)
        entity = f"tiingo.news:{article_id}"

        def row(field, value, at=known_at, dimension="", attributes=(), on=entity, custody=custody):
            return Observation(
                entity=on,
                field=field,
                event_time=event_time,
                value=value,
                dimension=dimension,
                source_known_at=at,
                attributes=tuple(sorted([*attributes, ("custody", custody)])),
            )

        title, title_sanitized = _clean_text(title)
        title_attributes = [("basis", basis)]
        if published is not None:
            title_attributes.append(("published", _utc_text(published)))
        if crawled is not None:
            title_attributes.append(("crawled", _utc_text(crawled)))
        if source is not None:
            title_attributes.append(("source", _attribute(source)))
        if url is not None:
            title_attributes.append(("url", _attribute(url)))
            title_attributes.append(("url_sha256", _sha256(url)))
        if len(title) > MAX_VALUE_TEXT:
            title_attributes.append(("title_truncated", "true"))
        if title_sanitized:
            title_attributes.append(("sanitized", "true"))
        yield row("news.title", title[:MAX_VALUE_TEXT], attributes=title_attributes)
        canonical = json.dumps(item, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        yield row("news.digest", _sha256(canonical))
        if include_description and description:
            attributes = [("description_sha256", _sha256(description))]
            text, sanitized = _clean_text(description)
            if len(text) > MAX_VALUE_TEXT:
                attributes.append(("truncated", "true"))
            if sanitized:
                attributes.append(("sanitized", "true"))
            yield row("news.description", text[:MAX_VALUE_TEXT], attributes=attributes)
        if tickers:
            value = "|".join(sorted(set(tickers)))
            yield row(
                "news.tickers",
                value,
                tagged_at,
                attributes=[("basis", tagging)],
                custody=tag_custody,
            )
        if tags:
            value = "|".join(sorted(set(tags)))
            yield row(
                "news.tags",
                value,
                tagged_at,
                attributes=[("basis", tagging)],
                custody=tag_custody,
            )
        mentions = dict.fromkeys(t.upper() for t in tickers if _MENTION.match(t.upper()))
        for symbol in mentions:
            attributes = [("article", entity)]
            if source is not None:
                attributes.append(("source", _attribute(source)))
            yield row(
                "news.mention",
                True,
                tagged_at,
                dimension=str(article_id),
                attributes=attributes,
                on=f"tiingo:{symbol}",
                custody=tag_custody,
            )

    def _tagging_known_at(self, known_at: str, retrieved_at: str) -> tuple[str, str]:
        if self.policy.tagging_basis == "trust_vendor":
            return known_at, "trust_vendor"
        age = parse_utc(retrieved_at) - parse_utc(known_at)
        if age.total_seconds() <= self.policy.tagging_fresh_seconds:
            return known_at, "fresh_article"
        return retrieved_at, "retrieved_stale_article"


def _custody(tagging: str, filtered: bool) -> tuple[str, str]:
    """``(text custody, tag custody)`` from the tagging basis. An unfiltered stale article's
    text keeps its own ``known_at``, so only its tag rows are a backfill."""
    if tagging == "trust_vendor":
        return CUSTODY_VENDOR_ASSERTED, CUSTODY_VENDOR_ASSERTED
    if tagging == "fresh_article":
        return CUSTODY_PIT_CLEAN, CUSTODY_PIT_CLEAN
    if filtered:
        return CUSTODY_FILTER_BACKFILL, CUSTODY_FILTER_BACKFILL
    return CUSTODY_PIT_CLEAN, CUSTODY_TAG_BACKFILL


def _chunks(start: str, end: str, days: int) -> Iterable[tuple[str, str]]:
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    while first <= last:
        stop = min(first + timedelta(days=days - 1), last)
        yield first.isoformat(), stop.isoformat()
        first = stop + timedelta(days=1)


def _articles(content: bytes) -> list[Any]:
    try:
        document = json.loads(content)
    except ValueError:
        raise ConnectorError("Tiingo news payload is not JSON") from None
    if not isinstance(document, list):
        raise ConnectorError("Tiingo news payload is not a list of articles")
    return document


def _fragment(reference: str) -> dict[str, str]:
    parsed = parse_qs(urlsplit(reference).fragment, keep_blank_values=True)
    return {name: values[-1] for name, values in parsed.items()}


def _optional_text(item: Mapping[str, Any], name: str) -> str | None:
    value = item.get(name)
    if value is None or isinstance(value, str):
        return value
    raise ConnectorError(f"a Tiingo news article {name} is not text")


def _text_list(item: Mapping[str, Any], name: str) -> list[str]:
    value = item.get(name)
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConnectorError(f"a Tiingo news article {name} is not a list of strings")
    return [v for v in value if v]


def _clean_text(text: str) -> tuple[str, bool]:
    """Row text with ``\r\n``/``\r`` as ``\n`` and other C0/DEL characters as spaces;
    the flag is true when anything changed."""
    cleaned = _UNSAFE_TEXT.sub(" ", text.replace("\r\n", "\n").replace("\r", "\n"))
    return cleaned, cleaned != text


def _attribute(text: str) -> str:
    """An attribute value: every control character becomes a space, then truncated."""
    return _CONTROL.sub(" ", text)[:MAX_ATTRIBUTE_TEXT]


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _utc_text(instant) -> str:
    if instant.microsecond:
        return instant.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return format_utc(instant)
