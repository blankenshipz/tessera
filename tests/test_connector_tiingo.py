"""Tiingo news and EOD connectors (ADR 0199). Network mocked; tickers, articles and prices
synthetic. No live vendor call and no real token anywhere."""

from __future__ import annotations

import hashlib
import json
import logging
import sys
from datetime import timedelta
from importlib.metadata import EntryPoint
from pathlib import Path

import httpx
import pytest

TIINGO_SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-connector-tiingo" / "src"
if str(TIINGO_SRC) not in sys.path:
    sys.path.insert(0, str(TIINGO_SRC))

from tessera_connector_tiingo import (  # noqa: E402
    EodPolicy,
    NewsPolicy,
    TiingoEodConnector,
    TiingoEodRequest,
    TiingoHttpConfig,
    TiingoNewsConnector,
    TiingoNewsRequest,
    ceil_utc,
    eod_known_at,
    news_known_at,
    parse_vendor_instant,
)

from tessera_control import connector_kit  # noqa: E402
from tessera_control.connector_kit import (  # noqa: E402
    ConnectorError,
    FetchContext,
    RawCustody,
    RawPayload,
    discover_connectors,
    ingest,
    provenance_of,
    secret_like,
)
from tessera_control.dated_rows import DatedRowLog, format_utc, parse_utc, write_cut  # noqa: E402

KEY = "0123456789abcdef0123456789abcdef01234567"  # synthetic
NOW = "2026-11-25T12:00:00Z"
NEWS_WINDOW = {"start": "2024-03-01", "end": "2024-03-01"}
EOD_WINDOW = {"start": "2024-01-01", "end": "2024-12-31"}
# A source filter does not select articles by Tiingo's tagging, so rows keep the article's
# own known_at under the strict default (a ticker or tag filter does not).
BY_SOURCE = {"sources": ["example.com"]}


class Clock:
    def __init__(self, now: str = NOW):
        self.now = now

    def __call__(self) -> str:
        return self.now


class Ticking:
    """A kit clock that advances one second per call (distinct ``retrieved_at`` values)."""

    def __init__(self, start: str = NOW):
        self.at = parse_utc(start)

    def __call__(self) -> str:
        self.at += timedelta(seconds=1)
        return format_utc(self.at)


def _article(article_id, **fields):
    article = {
        "id": article_id,
        "title": f"Synthetic headline {article_id}",
        "description": f"Synthetic description {article_id}",
        "url": f"https://example.com/news/{article_id}",
        "source": "example.com",
        "publishedDate": "2024-03-01T10:00:00Z",
        "crawlDate": "2024-03-01T10:05:00.123456+00:00",
        "tickers": ["syna"],
        "tags": ["Synthetic"],
    }
    article.update(fields)
    return article


def _first_page(request, articles):
    """``articles`` for offset 0 and an empty page after it (the short-page confirmation)."""
    body = articles if request.url.params.get("offset", "0") == "0" else []
    return httpx.Response(200, content=json.dumps(body).encode())


class Feed:
    """Serves ``articles`` by ``offset``/``limit``, like the Tiingo news endpoint."""

    def __init__(self, articles, *, extra=0):
        self.articles, self.extra = articles, extra
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        offset = int(request.url.params.get("offset", "0"))
        limit = int(request.url.params.get("limit", "1000"))
        page = self.articles[offset : offset + limit + self.extra]
        return httpx.Response(200, content=json.dumps(page).encode())


def _bar(day, **fields):
    bar = {
        "date": f"{day}T00:00:00.000Z",
        "open": 10.0,
        "high": 11.0,
        "low": 9.5,
        "close": 10.5,
        "volume": 1000,
        "adjOpen": 5.0,
        "adjHigh": 5.5,
        "adjLow": 4.75,
        "adjClose": 5.25,
        "adjVolume": 2000,
        "divCash": 0.0,
        "splitFactor": 1.0,
    }
    bar.update(fields)
    return bar


META = {
    "ticker": "syna",
    "name": "Synthetic Alpha Corp",
    "exchangeCode": "SYNX",
    "startDate": "2001-01-02",
    "endDate": "2024-12-31",
    "description": "A synthetic issuer used only in tests.",
}


class Prices:
    """Serves ``bars`` for every ``/prices`` call and ``META`` for a meta call."""

    def __init__(self, bars, meta=META):
        self.bars, self.meta = bars, meta
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = self.bars if request.url.path.endswith("/prices") else self.meta
        return httpx.Response(200, content=json.dumps(body).encode())


def _build(cls, handler, **options):
    sleeps: list[float] = []
    connector = cls(
        api_key=KEY,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=sleeps.append,
        monotonic=lambda: 0.0,
        **options,
    )
    return connector, sleeps


def _news(handler, **options):
    return _build(TiingoNewsConnector, handler, **options)


def _eod(handler, **options):
    return _build(TiingoEodConnector, handler, **options)


def _stores(root: Path):
    return DatedRowLog(root / "l.jsonl"), RawCustody(root / "raw")


def _ingest(connector, root, request, *, window, clock=None, log=None, custody=None):
    if log is None:
        log, custody = _stores(root)
    report = ingest(
        connector,
        {**request, "window": window},
        log=log,
        custody=custody,
        clock=clock or Clock(),
        redact=(KEY,),
    )
    return report, log, custody


def _ingest_news(connector, root, request=None, **options):
    options.setdefault("window", NEWS_WINDOW)
    return _ingest(
        connector, root, {"tickers": ["SYNA"]} if request is None else request, **options
    )


def _ingest_eod(connector, root, request=None, **options):
    options.setdefault("window", EOD_WINDOW)
    return _ingest(
        connector, root, {"tickers": ["SYNA"]} if request is None else request, **options
    )


def _no_key_on_disk(root: Path):
    for path in root.rglob("*"):
        if path.is_file():
            assert KEY.encode() not in path.read_bytes(), path


def _row(log, entity, field, dimension=""):
    rows = [r for r in log.rows() if (r.entity, r.field, r.dimension) == (entity, field, dimension)]
    assert rows, (entity, field)
    return rows


# -- transport and secret ----------------------------------------------------------------


def test_token_travels_in_the_authorization_header_only(tmp_path):
    feed, prices = Feed([_article(1)]), Prices([_bar("2024-01-12")])
    assert _ingest_news(_news(feed)[0], tmp_path / "n")[0].status == "appended"
    request = {"tickers": ["SYNA"], "include_meta": True}
    assert _ingest_eod(_eod(prices)[0], tmp_path / "e", request)[0].status == "appended"
    recorded = feed.requests + prices.requests
    assert len(recorded) == 4  # news page, its short-page confirmation, prices, meta
    for sent in recorded:
        assert sent.headers["Authorization"] == f"Token {KEY}"
        assert sent.headers["Accept"] == "application/json"
        assert sent.url.scheme == "https" and sent.url.host == "api.tiingo.com"
        assert not any("token" in name.lower() for name in sent.url.params)
        assert KEY not in str(sent.url)


def test_the_token_never_reaches_custody_the_log_the_report_or_repr(tmp_path):
    news, _ = _news(Feed([_article(1), _article(2)]))
    eod, _ = _eod(Prices([_bar("2024-01-12")]))
    for connector, run in ((news, _ingest_news), (eod, _ingest_eod)):
        root = tmp_path / connector.connector_id
        report, log, custody = run(connector, root)
        assert report.status == "appended"
        references = [p["reference"] for p in report.to_json()["payloads"]]
        assert references and all(KEY not in r and "token" not in r.lower() for r in references)
        assert KEY not in json.dumps(report.to_json())
        assert KEY not in json.dumps(custody.journal()) and KEY not in json.dumps(custody.index())
        assert KEY not in repr(connector) and KEY not in repr(connector._http)
        assert KEY not in json.dumps(connector.public_config())
        assert KEY not in log.path.read_text()
    _no_key_on_disk(tmp_path)


def test_errors_are_fixed_text_without_the_token(tmp_path):
    def refuse(request):
        return httpx.Response(401, text=f"Invalid token {KEY} for {request.url}")

    report, log, _ = _ingest_news(_news(refuse)[0], tmp_path / "a")
    assert report.status == "halted" and "refused the token (HTTP 401)" in report.error
    assert KEY not in report.error and list(log.rows()) == []

    def unreachable(request):
        raise httpx.ConnectError(f"cannot reach {request.url} {request.headers}", request=request)

    connector, sleeps = _news(unreachable)
    report, _, _ = _ingest_news(connector, tmp_path / "b")
    assert report.error.endswith("Tiingo request failed: ConnectError")
    assert KEY not in report.error and "example" not in report.error
    assert sleeps == [1.0, 0.25, 2.0, 0.25, 4.0, 0.25]  # three retries with backoff

    def echo(request):
        return _first_page(request, [_article(1, description=f"see {KEY}")])

    report, log, custody = _ingest_news(_news(echo)[0], tmp_path / "c")
    assert report.status == "halted" and "echoed the API token" in report.error
    assert custody.index() == [] and list(log.rows()) == []

    redirected: list[httpx.Request] = []

    def redirect(request):
        redirected.append(request)
        return httpx.Response(302, headers={"Location": "https://example.com/elsewhere"})

    report, _, _ = _ingest_news(_news(redirect)[0], tmp_path / "d")
    assert "refusing to follow" in report.error and len(redirected) == 1

    report, _, _ = _ingest_eod(_eod(lambda r: httpx.Response(404))[0], tmp_path / "e")
    assert report.error.endswith("(HTTP 404): /tiingo/daily/syna/prices")
    _no_key_on_disk(tmp_path)


def test_public_config_has_no_secret_like_field_name():
    for cls in (TiingoNewsConnector, TiingoEodConnector):
        connector = cls(api_key=KEY)
        provenance = provenance_of(connector)
        assert provenance.licence_label == "tiingo-internal-use"
        assert provenance.known_at_basis == "source"
        config = connector.public_config()
        assert [name for name in config if secret_like(name)] == []
        assert config["base_url"] == "https://api.tiingo.com"
    assert TiingoNewsConnector(api_key=KEY).public_config()["endpoint"] == "tiingo/news"
    assert TiingoEodConnector(api_key=KEY).public_config()["endpoint"] == "tiingo/daily"


def test_requests_are_spaced_and_5xx_and_transport_errors_back_off(tmp_path):
    statuses = [503, 503, 200]
    seen: list[httpx.Request] = []

    def flaky(request):
        seen.append(request)
        status = statuses.pop(0) if statuses else 200
        if status == 200:
            return _first_page(request, [_article(1)])
        return httpx.Response(status, content=b'{"detail": "busy"}')

    connector, sleeps = _news(flaky)
    report, log, _ = _ingest_news(connector, tmp_path / "a")
    assert report.status == "appended" and len(seen) == 4  # two retries, page, confirmation
    assert sleeps == [1.0, 0.25, 2.0, 0.25, 0.25]
    assert len(report.payloads) == 2

    calls = {"n": 0}

    def drops_once(request):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ReadTimeout("slow", request=request)
        return _first_page(request, [_article(1)])

    report, _, _ = _ingest_news(_news(drops_once)[0], tmp_path / "b")
    assert report.status == "appended" and calls["n"] == 3

    always = _news(lambda r: httpx.Response(502), http=TiingoHttpConfig(max_retries=1))[0]
    report, _, _ = _ingest_news(always, tmp_path / "c")
    assert report.error.endswith("Tiingo returned HTTP 502")

    # Two tickers: consecutive requests are spaced by the configured interval.
    two, sleeps = _eod(Prices([_bar("2024-01-12")]))
    assert _ingest_eod(two, tmp_path / "d", {"tickers": ["SYNA", "SYNB"]})[0].status == "appended"
    assert sleeps == [pytest.approx(0.25)]


def test_429_halts_without_retry_unless_a_short_retry_after_is_given(tmp_path):
    for case, headers, expect_requests, expect_status in (
        ("none", {}, 1, "halted"),
        ("short", {"Retry-After": "2"}, 3, "appended"),
        ("zero", {"Retry-After": "0"}, 3, "appended"),
        ("long", {"Retry-After": "3600"}, 1, "halted"),
        ("date", {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}, 1, "halted"),
    ):
        seen: list[httpx.Request] = []

        def limited(request, headers=headers, seen=seen):
            seen.append(request)
            if len(seen) == 1:
                return httpx.Response(429, headers=headers)
            return _first_page(request, [_article(1)])

        connector, sleeps = _news(limited)
        report, log, _ = _ingest_news(connector, tmp_path / case)
        assert report.status == expect_status, case
        assert len(seen) == expect_requests, case
        if expect_status == "halted":
            assert "usage limit reached (HTTP 429)" in report.error
            assert list(log.rows()) == []
        else:
            assert float(headers["Retry-After"]) in sleeps

    # A second 429 after the one retry halts.
    connector, _ = _news(lambda r: httpx.Response(429, headers={"Retry-After": "1"}))
    report, _, _ = _ingest_news(connector, tmp_path / "twice")
    assert report.status == "halted" and "HTTP 429" in report.error


def test_the_request_budget_halts_the_run(tmp_path):
    feed = Feed([_article(i) for i in range(1, 8)])
    connector, _ = _news(
        feed,
        http=TiingoHttpConfig(max_requests_per_run=3),
        policy=NewsPolicy(page_limit=2),
    )
    report, log, _ = _ingest_news(connector, tmp_path)
    assert report.status == "halted" and "request budget for this run is spent" in report.error
    assert "narrow the request" in report.error
    assert len(feed.requests) == 3 and list(log.rows()) == []
    # The budget is per run: a fresh run starts with a full budget again.
    report, _, _ = _ingest_news(connector, tmp_path / "again", window=NEWS_WINDOW)
    assert len(feed.requests) == 6


def test_operator_config_builds_it_and_bad_settings_are_refused():
    news = TiingoNewsConnector.from_operator({}, {"api_key": KEY})
    assert news.public_config()["base_url"] == "https://api.tiingo.com"
    assert news.public_config()["max_requests_per_run"] == 40
    assert TiingoNewsConnector.runnable() and TiingoEodConnector.runnable()
    assert TiingoNewsConnector.secret_names == TiingoEodConnector.secret_names == ("api_key",)
    eod = TiingoEodConnector.from_operator(
        {
            "eod_availability": "same_day_2000_et",
            "licence_label": "tiingo-commercial-internal",
            "min_interval_seconds": 0.5,
        },
        {"api_key": KEY},
    )
    assert eod.public_config()["eod_availability"] == "same_day_2000_et"
    assert eod.provenance().licence_label == "tiingo-commercial-internal"
    assert TiingoEodConnector.licence_label == "tiingo-internal-use"  # class default untouched
    tuned = TiingoNewsConnector.from_operator(
        {"tagging_basis": "trust_vendor", "chunk_days": 3}, {"api_key": KEY}
    )
    assert tuned.policy == NewsPolicy(tagging_basis="trust_vendor", chunk_days=3)

    refused = [
        ({}, {}, "missing or malformed"),
        ({}, {"api_key": "short"}, "missing or malformed"),
        ({}, {"api_key": KEY + "!"}, "missing or malformed"),
        ({"base_url": "http://api.tiingo.com"}, {"api_key": KEY}, "https"),
        ({"min_interval_seconds": 0.01}, {"api_key": KEY}, "at least 0.05"),
        ({"max_retries": 9}, {"api_key": KEY}, "max_retries"),
        ({"max_requests_per_run": 0}, {"api_key": KEY}, "max_requests_per_run"),
        ({"max_retries": True}, {"api_key": KEY}, "integer"),
        ({"apikey_typo": 1}, {"api_key": KEY}, "unknown Tiingo setting"),
        ({"eod_availability": "same_day_1730_et"}, {"api_key": KEY}, "unknown Tiingo setting"),
        ({"licence_label": "public-domain"}, {"api_key": KEY}, "not a public one"),
        ({"licence_label": "Bad Label"}, {"api_key": KEY}, "lowercase slug"),
        ({"chunk_days": 30}, {"api_key": KEY}, "chunk_days"),
        ({"page_limit": 5000}, {"api_key": KEY}, "page_limit"),
    ]
    for settings, secrets, message in refused:
        with pytest.raises(ConnectorError, match=message):
            TiingoNewsConnector.from_operator(settings, secrets)
    for settings, message in (
        ({"eod_availability": "same_day_0000_et"}, "eod_availability"),
        ({"unfinished_bars": "keep"}, "unfinished_bars"),
        ({"licence_label": "synthetic"}, "not a public one"),
        ({"tagging_basis": "strict"}, "unknown Tiingo setting"),
    ):
        with pytest.raises(ConnectorError, match=message):
            TiingoEodConnector.from_operator(settings, {"api_key": KEY})
    # The token is never echoed by a refusal.
    with pytest.raises(ConnectorError) as refusal:
        TiingoNewsConnector.from_operator({"base_url": "http://x"}, {"api_key": KEY})
    assert KEY not in str(refusal.value)


# -- news --------------------------------------------------------------------------------


def test_news_pages_follow_the_offset_until_a_short_page():
    feed = Feed([_article(i, tags=[], description=None) for i in range(1, 2301)])
    connector, _ = _news(feed)
    request = {"tickers": ["SYNA"], "window": NEWS_WINDOW}
    payloads = list(connector.fetch(request, FetchContext(Clock())))
    # The short third page is confirmed by one more request right after its last article.
    assert [r.url.params["offset"] for r in feed.requests] == ["0", "1000", "2000", "2300"]
    for sent in feed.requests:
        params = sent.url.params
        assert params["sortBy"] == "crawlDate" and params["limit"] == "1000"
        assert (params["startDate"], params["endDate"]) == ("2024-03-01", "2024-03-01")
        assert params["tickers"] == "syna"
    assert [len(json.loads(p.content)) for p in payloads] == [1000, 1000, 300, 0]
    assert payloads[0].reference == (
        "https://api.tiingo.com/tiingo/news?endDate=2024-03-01&limit=1000&offset=0"
        "&sortBy=crawlDate&startDate=2024-03-01&tickers=syna#desc=1&end=2024-03-01"
        "&start=2024-03-01"
    )
    assert payloads[0].media_type == "application/json" and payloads[0].retrieved_at == NOW


def test_news_window_is_chunked_by_day_and_tickers_by_batch():
    feed = Feed([])
    connector, _ = _news(feed)
    tickers = [f"SYN{i:02d}" for i in range(30)]
    window = {"start": "2024-03-01", "end": "2024-03-03"}
    request = {"tickers": tickers, "sources": ["example.com"], "tags": ["Synthetic"]}
    list(connector.fetch({**request, "window": window}, FetchContext(Clock())))
    sent = [
        (
            len(r.url.params["tickers"].split(",")),
            r.url.params["startDate"],
            r.url.params["endDate"],
        )
        for r in feed.requests
    ]
    assert sent == [
        (25, "2024-03-01", "2024-03-01"),
        (25, "2024-03-02", "2024-03-02"),
        (25, "2024-03-03", "2024-03-03"),
        (5, "2024-03-01", "2024-03-01"),
        (5, "2024-03-02", "2024-03-02"),
        (5, "2024-03-03", "2024-03-03"),
    ]
    assert all(r.url.params["tickers"] == r.url.params["tickers"].lower() for r in feed.requests)
    assert {(r.url.params["source"], r.url.params["tags"]) for r in feed.requests} == {
        ("example.com", "Synthetic")
    }

    feed = Feed([])
    wide, _ = _news(feed, policy=NewsPolicy(chunk_days=2))
    list(wide.fetch({"firehose": True, "window": window}, FetchContext(Clock())))
    assert [(r.url.params["startDate"], r.url.params["endDate"]) for r in feed.requests] == [
        ("2024-03-01", "2024-03-02"),
        ("2024-03-03", "2024-03-03"),
    ]
    assert all("tickers" not in r.url.params for r in feed.requests)


def test_a_page_longer_than_the_limit_or_too_many_pages_halts(tmp_path):
    articles = [_article(i) for i in range(1, 6)]
    connector, _ = _news(Feed(articles, extra=1), policy=NewsPolicy(page_limit=2))
    report, log, _ = _ingest_news(connector, tmp_path / "long")
    assert report.status == "halted" and "more news articles than the page limit" in report.error
    assert list(log.rows()) == []

    feed = Feed(articles)
    connector, _ = _news(feed, policy=NewsPolicy(page_limit=1, max_pages_per_chunk=2))
    report, log, _ = _ingest_news(connector, tmp_path / "many")
    assert report.status == "halted" and "more than 2 pages" in report.error
    assert "narrow the request" in report.error
    assert len(feed.requests) == 2 and list(log.rows()) == []


def test_known_at_is_the_later_of_published_and_crawl(tmp_path):
    articles = [
        _article(1, publishedDate="2024-03-01T10:00:00Z", crawlDate="2024-03-01T10:05:00Z"),
        _article(2, publishedDate="2024-03-01T09:30:00Z", crawlDate="2024-03-01T09:00:00Z"),
    ]
    report, log, _ = _ingest_news(_news(Feed(articles))[0], tmp_path, BY_SOURCE)
    assert report.status == "appended"
    first = _row(log, "tiingo.news:1", "news.title")[0]
    second = _row(log, "tiingo.news:2", "news.title")[0]
    assert first.known_at == "2024-03-01T10:05:00Z" and second.known_at == "2024-03-01T09:30:00Z"
    assert dict(first.attributes)["basis"] == "max_published_crawl"
    # event_time is the crawl date (the one the source cannot change).
    assert second.event_time == "2024-03-01T09:00:00Z"

    def titles(at):
        return {v.row.entity for v in log.as_of(at, fields=["news.title"])}

    assert titles("2024-03-01T09:29:59Z") == set()
    assert titles("2024-03-01T09:30:00Z") == {"tiingo.news:2"}
    assert titles("2024-03-01T10:04:59Z") == {"tiingo.news:2"}
    assert titles("2024-03-01T10:05:00Z") == {"tiingo.news:1", "tiingo.news:2"}


def test_known_at_fallbacks(tmp_path):
    retrieved = "2024-03-05T00:00:00Z"
    assert news_known_at(None, "2024-03-01T10:00:00Z", retrieved) == (
        "2024-03-01T10:00:00Z",
        "crawl_only",
    )
    assert news_known_at("2024-03-01T10:00:00Z", None, retrieved) == (
        retrieved,
        "retrieved_fallback",
    )
    # A publishedDate more than a day after crawlDate is implausible: crawlDate is used.
    assert news_known_at("2030-01-01T00:00:00Z", "2024-03-01T10:00:00Z", retrieved) == (
        "2024-03-01T10:00:00Z",
        "crawl_published_implausible",
    )
    assert news_known_at("2024-03-02T09:00:00Z", "2024-03-01T10:00:00Z", retrieved) == (
        "2024-03-02T09:00:00Z",
        "max_published_crawl",
    )
    # Fractions round up; offsets and naive text normalise to UTC.
    assert news_known_at(None, "2024-03-01T10:00:00.2Z", retrieved)[0] == "2024-03-01T10:00:01Z"
    assert news_known_at(None, "2024-03-01T12:00:00+02:00", retrieved)[0] == (
        "2024-03-01T10:00:00Z"
    )
    assert news_known_at(None, "2024-03-01 10:00:00", retrieved)[0] == "2024-03-01T10:00:00Z"
    assert news_known_at(None, "2024-03-01T05:00:00-0500", retrieved)[0] == ("2024-03-01T10:00:00Z")
    assert news_known_at(None, "2024-03-01T10:00:00Z", retrieved, lag_seconds=60)[0] == (
        "2024-03-01T10:01:00Z"
    )
    # known_at never depends on the download time: a lag past it is not capped (the
    # connector skips such an article until a later run).
    assert news_known_at(None, "2024-03-04T23:59:30Z", retrieved, lag_seconds=60) == (
        "2024-03-05T00:00:30Z",
        "crawl_only",
    )
    assert news_known_at(None, "2024-03-04T23:59:30Z", "2030-01-01T00:00:00Z") == (
        "2024-03-04T23:59:30Z",
        "crawl_only",
    )
    assert ceil_utc(parse_vendor_instant("2024-03-01T10:00:00.000001Z")) == "2024-03-01T10:00:01Z"
    for bad in ("", "2024-03-01", "2024-02-30T00:00:00Z", "1985-01-01T00:00:00Z", 17, None):
        assert parse_vendor_instant(bad) is None
    with pytest.raises(ConnectorError, match="neither a valid"):
        news_known_at(None, "garbage", retrieved)

    articles = [
        _article(1, publishedDate=None, crawlDate="2024-03-01T10:00:00.5Z"),
        _article(2, publishedDate="2024-03-01T10:00:00Z", crawlDate=None),
        _article(3, publishedDate="2099-01-01T00:00:00Z", crawlDate="2024-03-01T10:00:00Z"),
    ]
    # A source filter does not select by tagging, so rows keep the article's own known_at.
    report, log, _ = _ingest_news(_news(Feed(articles))[0], tmp_path, BY_SOURCE)
    assert report.status == "appended"
    rows = {r.entity: r for r in log.rows() if r.field == "news.title"}
    assert rows["tiingo.news:1"].known_at == "2024-03-01T10:00:01Z"
    assert rows["tiingo.news:1"].event_time == "2024-03-01T10:00:00Z"
    assert rows["tiingo.news:2"].known_at == NOW
    assert dict(rows["tiingo.news:2"].attributes)["basis"] == "retrieved_fallback"
    assert rows["tiingo.news:3"].known_at == "2024-03-01T10:00:00Z"
    assert dict(rows["tiingo.news:3"].attributes)["basis"] == "crawl_published_implausible"


def test_malformed_timestamps_fall_back_or_halt_by_policy(tmp_path):
    articles = [_article(1, publishedDate="not a date", crawlDate="2024-03-01T10:00:00Z")]
    report, log, _ = _ingest_news(_news(Feed(articles))[0], tmp_path / "fallback", BY_SOURCE)
    assert report.status == "appended"
    title = _row(log, "tiingo.news:1", "news.title")[0]
    assert dict(title.attributes)["basis"] == "crawl_only" and "published" not in dict(
        title.attributes
    )
    connector, _ = _news(Feed(articles), policy=NewsPolicy(timestamp_errors="halt"))
    report, log, _ = _ingest_news(connector, tmp_path / "halt")
    assert report.status == "halted" and "malformed timestamp" in report.error
    assert list(log.rows()) == []
    neither = [_article(1, publishedDate="bad", crawlDate=None)]
    for mode in ("fallback", "halt"):
        connector, _ = _news(Feed(neither), policy=NewsPolicy(timestamp_errors=mode))
        report, log, _ = _ingest_news(connector, tmp_path / f"neither-{mode}")
        assert report.status == "halted" and list(log.rows()) == []
    for broken, message in (
        (_article(True), "id is not an integer"),
        (_article("7"), "id is not an integer"),
        (_article(1, title=None), "title is not text"),
        (_article(1, tickers="SYNA"), "tickers is not a list of strings"),
        (_article(1, tags=[1]), "tags is not a list of strings"),
        ("not an object", "not an object"),
    ):
        root = tmp_path / f"broken-{len(list(tmp_path.glob('broken-*')))}"
        report, log, _ = _ingest_news(_news(Feed([broken]))[0], root)
        if message == "title is not text":
            # A null title is stored as an empty title flagged title_missing.
            assert report.status == "appended", report
            title = _row(log, "tiingo.news:1", "news.title")[0]
            assert title.value == "" and dict(title.attributes)["title_missing"] == "true"
            continue
        assert report.status == "halted" and message in report.error, message
        assert list(log.rows()) == []
    report, _, _ = _ingest_news(
        _news(lambda r: httpx.Response(200, json={"detail": "x"}))[0], tmp_path / "obj"
    )
    assert report.status == "halted" and "not a list of articles" in report.error


def test_ticker_and_tag_rows_are_known_at_download_for_a_stale_article(tmp_path):
    stale = [_article(1, publishedDate="2024-03-01T10:00:00Z", crawlDate="2024-03-01T10:05:00Z")]
    strict, _ = _news(Feed(stale))
    report, log, _ = _ingest_news(strict, tmp_path / "strict", BY_SOURCE)
    assert report.status == "appended"
    assert _row(log, "tiingo.news:1", "news.title")[0].known_at == "2024-03-01T10:05:00Z"
    for field in ("news.tickers", "news.tags"):
        row = _row(log, "tiingo.news:1", field)[0]
        assert row.known_at == NOW
        assert dict(row.attributes)["basis"] == "retrieved_stale_article"
    assert _row(log, "tiingo:SYNA", "news.mention", "1")[0].known_at == NOW

    # A ticker- or tag-filtered request selects the article by Tiingo's current tagging, so
    # under strict every row of a stale article is known at download, title included (F8).
    for request in ({"tickers": ["SYNA"]}, {"tags": ["Synthetic"]}):
        name = "filtered-" + next(iter(request))
        report, log, _ = _ingest_news(_news(Feed(stale))[0], tmp_path / name, request)
        assert report.status == "appended"
        assert {r.known_at for r in log.rows()} == {NOW}, request
        title = _row(log, "tiingo.news:1", "news.title")[0]
        assert dict(title.attributes)["basis"] == "retrieved_filtered_stale_article"
        assert dict(title.attributes)["crawled"] == "2024-03-01T10:05:00Z"
    # The default strict window is tagging_fresh_seconds; 0 stamps every tag at download.
    zero, _ = _news(Feed(stale), policy=NewsPolicy(tagging_fresh_seconds=0))
    report, log, _ = _ingest_news(
        zero, tmp_path / "zero", BY_SOURCE, clock=Clock("2024-03-01T10:06:00Z")
    )
    assert _row(log, "tiingo.news:1", "news.tickers")[0].known_at == "2024-03-01T10:06:00Z"
    assert _row(log, "tiingo.news:1", "news.title")[0].known_at == "2024-03-01T10:05:00Z"

    trusting, _ = _news(Feed(stale), policy=NewsPolicy(tagging_basis="trust_vendor"))
    report, log, _ = _ingest_news(trusting, tmp_path / "trust")
    assert _row(log, "tiingo.news:1", "news.title")[0].known_at == "2024-03-01T10:05:00Z"
    assert _row(log, "tiingo.news:1", "news.tickers")[0].known_at == "2024-03-01T10:05:00Z"
    assert _row(log, "tiingo:SYNA", "news.mention", "1")[0].known_at == "2024-03-01T10:05:00Z"
    assert strict.provenance().config_digest != trusting.provenance().config_digest

    # A fresh download keeps the article's known_at for its tags under the strict default.
    fresh_clock = Clock("2024-03-01T12:00:00Z")
    report, log, _ = _ingest_news(_news(Feed(stale))[0], tmp_path / "fresh", clock=fresh_clock)
    row = _row(log, "tiingo.news:1", "news.tickers")[0]
    assert row.known_at == "2024-03-01T10:05:00Z"
    assert dict(row.attributes)["basis"] == "fresh_article"


def test_news_rows_carry_the_documented_fields(tmp_path):
    long_title = "T" * 5000
    articles = [
        _article(
            9,
            title=long_title,
            tickers=["syna", "SYNA", "synb", "brk-a", "bad.dot"],
            tags=["Synthetic", "Alpha", "Synthetic"],
        )
    ]
    report, log, _ = _ingest_news(_news(Feed(articles))[0], tmp_path)
    assert report.status == "appended"
    title = _row(log, "tiingo.news:9", "news.title")[0]
    attributes = dict(title.attributes)
    assert len(title.value) == 4096 and attributes["title_truncated"] == "true"
    assert attributes["source"] == "example.com" and attributes["url"].startswith("https://")
    assert attributes["crawled"] == "2024-03-01T10:05:00.123456Z"
    assert len(attributes["url_sha256"]) == 64
    assert len(_row(log, "tiingo.news:9", "news.digest")[0].value) == 64
    assert _row(log, "tiingo.news:9", "news.description")[0].value == "Synthetic description 9"
    assert _row(log, "tiingo.news:9", "news.tickers")[0].value == "SYNA|bad.dot|brk-a|syna|synb"
    assert _row(log, "tiingo.news:9", "news.tags")[0].value == "Alpha|Synthetic"
    mentions = {r.entity for r in log.rows() if r.field == "news.mention"}
    assert mentions == {"tiingo:SYNA", "tiingo:SYNB", "tiingo:BRK-A"}
    mention = _row(log, "tiingo:BRK-A", "news.mention", "9")[0]
    assert mention.value is True and dict(mention.attributes)["article"] == "tiingo.news:9"

    quiet, _ = _news(Feed([_article(10)]))
    request = {"tickers": ["SYNA"], "include_description": False}
    report, log, _ = _ingest_news(quiet, tmp_path / "nodesc", request)
    assert not [r for r in log.rows() if r.field == "news.description"]
    assert report.payloads[0]["reference"].endswith("#desc=0&end=2024-03-01&start=2024-03-01")


def test_a_repeated_article_is_unchanged_and_an_edited_one_is_a_new_release(tmp_path):
    articles = [_article(1), _article(2)]
    connector, _ = _news(Feed(articles))
    log, custody = _stores(tmp_path)
    first, _, _ = _ingest_news(connector, tmp_path, BY_SOURCE, log=log, custody=custody)
    assert first.status == "appended"
    window = {"start": "2024-02-29", "end": "2024-03-01"}
    again, _, _ = _ingest_news(
        connector,
        tmp_path,
        BY_SOURCE,
        window=window,
        clock=Clock("2026-11-26T12:00:00Z"),
        log=log,
        custody=custody,
    )
    assert again.status == "unchanged" and again.appended == 0
    edited = [_article(1, title="Synthetic headline 1 (corrected)"), _article(2)]
    report, _, _ = _ingest_news(
        _news(Feed(edited))[0],
        tmp_path,
        BY_SOURCE,
        clock=Clock("2026-11-27T12:00:00Z"),
        log=log,
        custody=custody,
    )
    assert report.status == "appended" and report.corrections == 2  # title and digest
    assert "source_revised_history_in_place" in report.incidents
    releases = log.releases(_row(log, "tiingo.news:1", "news.title")[0].key)
    assert [r.value for r in releases] == [
        "Synthetic headline 1",
        "Synthetic headline 1 (corrected)",
    ]
    assert releases[1].known_at == "2026-11-27T12:00:00Z"


def test_news_request_validation(tmp_path):
    with pytest.raises(ValueError):
        TiingoNewsRequest.model_validate({})
    assert TiingoNewsRequest.model_validate({"firehose": True}).firehose
    for bad in (
        {"tickers": ["BRK.A"]},
        {"tickers": ["SYNA"], "api_key": KEY},
        {"tickers": ["SYNA"], "token": KEY},
        {"sources": ["Example.COM"]},
        {"tickers": ["x"] * 101},
        {"tickers": "SYNA"},
    ):
        with pytest.raises(ValueError):
            TiingoNewsRequest.model_validate(bad)
    report, _, _ = _ingest_news(_news(Feed([]))[0], tmp_path / "a", {})
    assert report.status == "halted" and report.error.endswith("the Tiingo news request is invalid")
    report, _, _ = _ingest_news(
        _news(Feed([]))[0], tmp_path / "b", window={"start": "2024-03-02", "end": "2024-03-01"}
    )
    assert "starts after it ends" in report.error
    report, _, _ = _ingest_news(_news(Feed([]))[0], tmp_path / "c", window={})
    assert "needs a window" in report.error


# -- end of day --------------------------------------------------------------------------


def test_eod_requests_one_call_per_ticker_with_the_window(tmp_path):
    prices = Prices([_bar("2024-01-12")])
    report, _, _ = _ingest_eod(_eod(prices)[0], tmp_path, {"tickers": ["SYNA", "synb", "SYNA"]})
    assert report.status == "appended"
    assert [r.url.path for r in prices.requests] == [
        "/tiingo/daily/syna/prices",
        "/tiingo/daily/synb/prices",
    ]
    for sent in prices.requests:
        assert dict(sent.url.params) == {
            "startDate": "2024-01-01",
            "endDate": "2024-12-31",
            "format": "json",
        }
        assert "resampleFreq" not in sent.url.params
    assert report.payloads[0]["reference"] == (
        "https://api.tiingo.com/tiingo/daily/syna/prices?endDate=2024-12-31&format=json"
        "&startDate=2024-01-01#groups=actions,raw"
    )
    report, _, _ = _ingest_eod(_eod(prices)[0], tmp_path / "dot", {"tickers": ["BRK.A"]})
    assert report.status == "halted" and "use dashes" in report.error
    for bad in ({"tickers": []}, {"tickers": ["SYNA"], "groups": ["intraday"]}, {"x": 1}):
        with pytest.raises(ValueError):
            TiingoEodRequest.model_validate(bad)


def test_default_known_at_is_six_new_york_time_next_day(tmp_path):
    # 2024-01-12 and 2024-07-12 are Fridays: known Saturday 06:00 New York (EST, then EDT).
    bars = [_bar("2024-01-12"), _bar("2024-07-12")]
    report, log, _ = _ingest_eod(_eod(Prices(bars))[0], tmp_path)
    assert report.status == "appended"
    close = {r.event_time[:10]: r for r in _row(log, "tiingo:SYNA", "close", "1d")}
    assert close["2024-01-12"].known_at == "2024-01-13T11:00:00Z"
    assert close["2024-07-12"].known_at == "2024-07-13T10:00:00Z"
    assert "provisional" not in dict(close["2024-01-12"].attributes)
    assert close["2024-01-12"].value == 10.5

    def closes(at):
        return [v.row.event_time[:10] for v in log.as_of(at, fields=["close"])]

    assert closes("2024-01-13T10:59:59Z") == []
    assert closes("2024-01-13T11:00:00Z") == ["2024-01-12"]


def test_same_day_policies_and_the_download_time_bound(tmp_path):
    late = "2026-11-25T12:00:00Z"
    assert eod_known_at("2024-01-12", late, "same_day_2000_et") == ("2024-01-13T01:00:00Z", False)
    assert eod_known_at("2024-01-12", late, "same_day_1730_et") == ("2024-01-12T22:30:00Z", False)
    assert eod_known_at("2024-07-12", late, "same_day_1730_et") == ("2024-07-12T21:30:00Z", False)
    # Downloaded at 18:00 New York on the bar's own day: not yet available under the later
    # bounds (known_at is never the download time); provisional under 17:30.
    early = "2024-01-12T23:00:00Z"
    assert eod_known_at("2024-01-12", early, "next_day_0600_et") is None
    assert eod_known_at("2024-01-12", early, "same_day_2000_et") is None
    assert eod_known_at("2024-01-12", early, "same_day_1730_et") == ("2024-01-12T22:30:00Z", True)
    assert eod_known_at("2024-01-12", "2024-01-13T01:00:00Z", "same_day_2000_et") == (
        "2024-01-13T01:00:00Z",
        False,
    )
    report, log, _ = _ingest_eod(
        _eod(Prices([_bar("2024-01-12")]))[0], tmp_path, clock=Clock(early)
    )
    assert report.status == "unchanged" and list(log.rows()) == []
    first_available = EodPolicy(eod_availability="same_day_1730_et")
    report, log, _ = _ingest_eod(
        _eod(Prices([_bar("2024-01-12")]), policy=first_available)[0],
        tmp_path / "1730",
        clock=Clock(early),
    )
    row = _row(log, "tiingo:SYNA", "close", "1d")[0]
    assert row.known_at == "2024-01-12T22:30:00Z"
    assert dict(row.attributes) == {"provisional": "true"}
    policy = EodPolicy(eod_availability="same_day_2000_et")
    report, log, _ = _ingest_eod(
        _eod(Prices([_bar("2024-01-12")]), policy=policy)[0], tmp_path / "b"
    )
    assert _row(log, "tiingo:SYNA", "open", "1d")[0].known_at == "2024-01-13T01:00:00Z"


def test_an_unfinished_bar_is_dropped_or_refused(tmp_path):
    during = Clock("2024-01-12T21:00:00Z")  # 16:00 New York: today's bar is not finished
    bars = [_bar("2024-01-11"), _bar("2024-01-12")]
    report, log, _ = _ingest_eod(_eod(Prices(bars))[0], tmp_path / "drop", clock=during)
    assert report.status == "appended"
    assert {r.event_time[:10] for r in log.rows()} == {"2024-01-11"}
    assert eod_known_at("2024-01-12", during(), "next_day_0600_et") is None
    refusing = _eod(Prices(bars), policy=EodPolicy(unfinished_bars="refuse"))[0]
    report, log, _ = _ingest_eod(refusing, tmp_path / "refuse", clock=during)
    assert report.status == "halted" and "was not finished" in report.error
    assert list(log.rows()) == []


def test_adjusted_fields_are_known_only_at_download_and_are_off_by_default(tmp_path):
    report, log, _ = _ingest_eod(_eod(Prices([_bar("2024-01-12")]))[0], tmp_path / "a")
    fields = {r.field for r in log.rows()}
    assert fields == {"open", "high", "low", "close", "volume", "div_cash", "split_factor"}
    request = {"tickers": ["SYNA"], "groups": ["adjusted"]}
    report, log, _ = _ingest_eod(_eod(Prices([_bar("2024-01-12")]))[0], tmp_path / "b", request)
    assert {r.field for r in log.rows()} == {
        "adj_open",
        "adj_high",
        "adj_low",
        "adj_close",
        "adj_volume",
    }
    assert {r.known_at for r in log.rows()} == {NOW}


def test_actions_are_written_every_day_and_a_late_split_is_a_restamped_correction(tmp_path):
    bars = [_bar("2024-01-11"), _bar("2024-01-12")]
    log, custody = _stores(tmp_path)
    report, _, _ = _ingest_eod(_eod(Prices(bars))[0], tmp_path, log=log, custody=custody)
    split_rows = _row(log, "tiingo:SYNA", "split_factor", "1d")
    dividend_rows = _row(log, "tiingo:SYNA", "div_cash", "1d")
    assert [r.value for r in split_rows] == [1.0, 1.0] and [r.value for r in dividend_rows] == [
        0.0,
        0.0,
    ]
    later = "2026-12-01T12:00:00Z"
    revised = [_bar("2024-01-11", splitFactor=2.0), _bar("2024-01-12")]
    report, _, _ = _ingest_eod(
        _eod(Prices(revised))[0], tmp_path, clock=Clock(later), log=log, custody=custody
    )
    assert report.status == "appended" and report.appended == 1 and report.corrections == 1
    assert "source_revised_history_in_place" in report.incidents
    key = ("tiingo:SYNA", "split_factor", "2024-01-11T00:00:00Z", "1d")
    releases = log.releases(key)
    assert [(r.value, r.known_at) for r in releases] == [
        (1.0, "2024-01-12T11:00:00Z"),
        (2.0, later),
    ]
    assert log.visible(key, "2024-06-01T00:00:00Z").value == 1.0


def test_bad_rows_halt_with_no_rows(tmp_path):
    cases = {
        "highlow": ([_bar("2024-01-12", high=9.0, low=9.5)], "low above its high"),
        "open": ([_bar("2024-01-12", open=12.0)], "outside low-high"),
        "volume": ([_bar("2024-01-12", volume=-1)], "negative volume"),
        "split": ([_bar("2024-01-12", splitFactor=0)], "non-positive splitFactor"),
        "dividend": ([_bar("2024-01-12", divCash=-0.5)], "negative divCash"),
        "price": ([_bar("2024-01-12", close=0)], "non-positive close"),
        "nan": ([_bar("2024-01-12", close="10.5")], "non-numeric close"),
        "midday": ([_bar("2024-01-12", date="2024-01-12T15:00:00Z")], "not dated at midnight"),
        "baddate": ([_bar("2024-02-30")], "impossible date"),
        "outside": ([_bar("2025-01-02")], "outside the window"),
        "repeat": ([_bar("2024-01-12"), _bar("2024-01-12")], "ascending date order"),
        "descend": ([_bar("2024-01-12"), _bar("2024-01-11")], "ascending date order"),
        "error": ({"detail": "Error: ticker not found"}, "not a list of bars"),
    }
    for name, (body, message) in cases.items():
        report, log, custody = _ingest_eod(_eod(Prices(body))[0], tmp_path / name)
        assert report.status == "halted" and message in report.error, name
        assert list(log.rows()) == [] and len(custody.index()) == 1, name
    nulls = [_bar("2024-01-12", volume=None, divCash=None)]
    report, log, _ = _ingest_eod(_eod(Prices(nulls))[0], tmp_path / "nulls")
    assert report.status == "appended"
    assert {r.field for r in log.rows()} == {"open", "high", "low", "close", "split_factor"}
    report, log, _ = _ingest_eod(_eod(Prices([]))[0], tmp_path / "empty")
    assert report.status == "unchanged" and len(report.payloads) == 1 and list(log.rows()) == []
    for text in ("2024-01-12", "2024-01-12T00:00:00Z", "2024-01-12T00:00:00+00:00"):
        report, log, _ = _ingest_eod(
            _eod(Prices([_bar("2024-01-12", date=text)]))[0], tmp_path / text.replace(":", "")
        )
        assert report.status == "appended", text


def test_meta_rows_are_known_at_download(tmp_path):
    prices = Prices([_bar("2024-01-12")])
    request = {"tickers": ["SYNA"], "include_meta": True}
    report, log, _ = _ingest_eod(_eod(prices)[0], tmp_path, request)
    assert [r.url.path for r in prices.requests] == [
        "/tiingo/daily/syna/prices",
        "/tiingo/daily/syna",
    ]
    assert prices.requests[1].url.params == httpx.QueryParams()
    meta = {r.field: r for r in log.rows() if r.dimension == "meta"}
    assert set(meta) == {
        "meta.name",
        "meta.exchange_code",
        "meta.start_date",
        "meta.end_date",
        "meta.description_sha256",
    }
    assert {r.known_at for r in meta.values()} == {NOW}
    assert {r.event_time for r in meta.values()} == {"2026-11-25T00:00:00Z"}
    assert meta["meta.end_date"].value == "2024-12-31"
    assert len(meta["meta.description_sha256"].value) == 64
    assert META["description"] not in log.path.read_text()
    report, _, _ = _ingest_eod(_eod(Prices([], meta=["x"]))[0], tmp_path / "bad", request)
    assert report.status == "halted" and "meta payload" in report.error


# -- round trip and packaging ------------------------------------------------------------


def test_dated_row_log_and_raw_custody_round_trip(tmp_path):
    news, _ = _news(Feed([_article(1), _article(2, tickers=["synb"])]))
    eod, _ = _eod(Prices([_bar("2024-01-11"), _bar("2024-01-12")]))
    runs = (
        (news, _ingest_news, None),
        (eod, _ingest_eod, {"tickers": ["SYNA"], "include_meta": True}),
    )
    for connector, run, request in runs:
        root = tmp_path / connector.connector_id
        report, log, custody = run(connector, root, request)
        assert report.status == "appended"
        replayed = []
        for entry in custody.index():
            assert entry["connector_id"] == connector.connector_id
            assert entry["media_type"] == "application/json"
            payload = RawPayload(
                reference=entry["reference"],
                content=custody.read(entry["sha256"]),
                retrieved_at=entry["retrieved_at"],
                media_type=entry["media_type"],
            )
            assert payload.sha256 == entry["sha256"]
            for obs in connector.normalize(payload):
                replayed.append(
                    (
                        obs.entity,
                        obs.field,
                        obs.event_time,
                        obs.dimension,
                        obs.value,
                        obs.source_known_at,
                        tuple(sorted(obs.attributes)),
                    )
                )
        logged = [
            (r.entity, r.field, r.event_time, r.dimension, r.value, r.known_at, r.attributes)
            for r in log.rows()
        ]
        assert sorted(replayed, key=repr) == sorted(logged, key=repr)
        write_cut(log, root / "cut", as_of=NOW, sources=[connector.provenance().cut_source()])
        written = json.loads((root / "cut" / "dated-rows.json").read_text())
        assert written["sources"] == [
            {
                "connector_id": connector.connector_id,
                "known_at_basis": "source",
                "licence_label": "tiingo-internal-use",
            }
        ]
        assert written["row_count"] > 0
    _no_key_on_disk(tmp_path)


def test_the_package_is_separate_and_registers_its_connectors():
    import tomllib

    package = TIINGO_SRC.parent
    project = tomllib.loads((package / "pyproject.toml").read_text())
    assert project["project"]["name"] == "tessera-connector-tiingo"
    assert "tessera-control" in project["project"]["dependencies"]
    assert not any("==" in dep for dep in project["project"]["dependencies"])
    points = project["project"]["entry-points"]["tessera.research_connectors"]
    assert points == {
        "tiingo_news": "tessera_connector_tiingo:TiingoNewsConnector",
        "tiingo_eod": "tessera_connector_tiingo:TiingoEodConnector",
    }
    root = tomllib.loads((package.parents[1] / "pyproject.toml").read_text())
    # Core never depends on, or ships, the Tiingo connector.
    assert "tessera-connector-tiingo" not in json.dumps(root["project"])
    assert not (package.parents[1] / "src" / "tessera_connector_tiingo").exists()
    assert TiingoNewsConnector.connector_id == "tiingo.news"
    assert TiingoEodConnector.connector_id == "tiingo.eod"
    assert TiingoNewsConnector.limits.max_window_days == 93
    assert TiingoEodConnector.limits.cost_cents_per_run == 0


# -- review regressions: point-in-time ----------------------------------------------------


def test_an_eod_bar_is_stored_only_after_its_bound_so_a_later_revision_is_restamped(tmp_path):
    window = {"start": "2024-01-11", "end": "2024-01-12"}
    bars = [_bar("2024-01-11"), _bar("2024-01-12")]
    log, custody = _stores(tmp_path)

    def run(body, at):
        report, _, _ = _ingest_eod(
            _eod(Prices(body))[0],
            tmp_path,
            window=window,
            clock=Clock(at),
            log=log,
            custody=custody,
        )
        return report

    # 21:00 New York on the bar's day: past 20:00 but before the 06:00 next-day bound, so the
    # 2024-01-12 bar is not stored at all (it would otherwise carry the download time).
    assert run(bars, "2024-01-13T02:00:00Z").status == "appended"
    assert {r.event_time[:10] for r in log.rows()} == {"2024-01-11"}
    report = run(bars, "2024-01-13T12:00:00Z")
    assert report.status == "appended"
    assert _row(log, "tiingo:SYNA", "close", "1d")[-1].known_at == "2024-01-13T11:00:00Z"
    # known_at is exactly the bound whatever the download time.
    for retrieved in ("2024-01-13T11:00:00Z", "2024-01-13T12:00:00Z", "2026-11-25T12:00:00Z"):
        assert eod_known_at("2024-01-12", retrieved, "next_day_0600_et") == (
            "2024-01-13T11:00:00Z",
            False,
        )
    revised = [_bar("2024-01-11"), _bar("2024-01-12", close=10.9, splitFactor=2.0)]
    report = run(revised, "2024-02-20T12:00:00Z")
    assert report.status == "appended" and report.revised_in_place == 2
    assert "source_revised_history_in_place" in report.incidents
    for field, old, new in (("close", 10.5, 10.9), ("split_factor", 1.0, 2.0)):
        key = ("tiingo:SYNA", field, "2024-01-12T00:00:00Z", "1d")
        assert [(r.value, r.known_at) for r in log.releases(key)] == [
            (old, "2024-01-13T11:00:00Z"),
            (new, "2024-02-20T12:00:00Z"),
        ]
        assert log.visible(key, "2024-01-15T00:00:00Z").value == old  # no lookahead
        assert log.visible(key, "2024-02-20T12:00:00Z").value == new


def test_eod_bounds_across_daylight_saving_boundaries():
    late = "2026-11-25T12:00:00Z"
    expected = {
        # Friday before DST starts (EST), and the Monday after (EDT).
        "2024-03-08": ("2024-03-09T11:00:00Z", "2024-03-09T01:00:00Z", "2024-03-08T22:30:00Z"),
        "2024-03-11": ("2024-03-12T10:00:00Z", "2024-03-12T00:00:00Z", "2024-03-11T21:30:00Z"),
        # Friday before DST ends (EDT), and the Monday after (EST).
        "2024-11-01": ("2024-11-02T10:00:00Z", "2024-11-02T00:00:00Z", "2024-11-01T21:30:00Z"),
        "2024-11-04": ("2024-11-05T11:00:00Z", "2024-11-05T01:00:00Z", "2024-11-04T22:30:00Z"),
    }
    for day, bounds in expected.items():
        for availability, bound in zip(
            ("next_day_0600_et", "same_day_2000_et", "same_day_1730_et"), bounds, strict=True
        ):
            assert eod_known_at(day, late, availability) == (bound, False), (day, availability)
            # One second before the bound the bar is not yet available.
            before = format_utc(parse_utc(bound) - timedelta(seconds=1))
            assert eod_known_at(day, before, availability) is None, (day, availability)
    # The next-day bound lands on the day the clocks change.
    assert eod_known_at("2024-03-09", late, "next_day_0600_et")[0] == "2024-03-10T10:00:00Z"
    assert eod_known_at("2024-11-02", late, "next_day_0600_et")[0] == "2024-11-03T11:00:00Z"


def test_news_known_at_is_never_capped_so_a_later_edit_is_restamped(tmp_path):
    # publishedDate after crawlDate (a source clock or zone error): known at 14:00.
    odd = {"publishedDate": "2024-03-01T14:00:00Z", "crawlDate": "2024-03-01T10:05:00Z"}
    log, custody = _stores(tmp_path)

    def run(article, at, **options):
        connector = _news(Feed([article]), **options)[0]
        report, _, _ = _ingest_news(
            connector, tmp_path, BY_SOURCE, clock=Clock(at), log=log, custody=custody
        )
        return report

    report = run(_article(1, **odd), "2024-03-01T11:00:00Z")
    assert report.status == "unchanged" and list(log.rows()) == []  # skipped, not capped
    assert len(custody.index()) == 2  # the page and its confirmation are still kept
    assert run(_article(1, **odd), "2024-03-01T15:00:00Z").status == "appended"
    title = _row(log, "tiingo.news:1", "news.title")[0]
    assert title.known_at == "2024-03-01T14:00:00Z"
    edited = _article(1, title="Synthetic headline 1 (edited)", **odd)
    report = run(edited, "2024-03-08T12:00:00Z")
    assert "source_revised_history_in_place" in report.incidents
    assert [(r.value, r.known_at) for r in log.releases(title.key)] == [
        ("Synthetic headline 1", "2024-03-01T14:00:00Z"),
        ("Synthetic headline 1 (edited)", "2024-03-08T12:00:00Z"),
    ]
    assert log.visible(title.key, "2024-03-02T00:00:00Z").value == "Synthetic headline 1"

    # A lag moves known_at later; inside the lag the article waits for a later run.
    log, custody = _stores(tmp_path / "lag")
    lagged = {"policy": NewsPolicy(known_at_lag_seconds=60)}
    report = run(_article(2), "2024-03-01T10:05:30Z", **lagged)
    assert report.status == "unchanged" and list(log.rows()) == []
    assert run(_article(2), "2024-03-01T10:07:00Z", **lagged).status == "appended"
    title = _row(log, "tiingo.news:2", "news.title")[0]
    assert title.known_at == "2024-03-01T10:06:01Z"  # crawl 10:05:00.123456 + 60 s, rounded up
    report = run(
        _article(2, title="Synthetic headline 2 (edited)"), "2024-03-09T00:00:00Z", **lagged
    )
    assert "source_revised_history_in_place" in report.incidents
    assert log.releases(title.key)[-1].known_at == "2024-03-09T00:00:00Z"
    assert log.visible(title.key, "2024-03-02T00:00:00Z").value == "Synthetic headline 2"


def test_news_text_with_whitespace_and_control_characters_is_stored_not_halted(tmp_path):
    vendor_title = "Line one\r\nLine two\tend\rlast"
    vendor_description = "Para one\n\nPara two\x00tail\x7f\x0b"
    articles = [
        _article(
            1,
            title=vendor_title,
            description=vendor_description,
            url="https://example.com/a\tb",
            source="example.com\n",
            tickers=["syna", "bad\nx"],
            tags=["Synthetic", "t\x00"],
        ),
        _article(2, description="Plain\n\twith newline and tab"),
        _article(3),
    ]
    report, log, _ = _ingest_news(_news(Feed(articles))[0], tmp_path, BY_SOURCE)
    assert report.status == "appended", report.error
    title = _row(log, "tiingo.news:1", "news.title")[0]
    assert title.value == "Line one\nLine two\tend\nlast"
    attributes = dict(title.attributes)
    assert attributes["sanitized"] == "true"
    assert attributes["source"] == "example.com " and attributes["url"] == "https://example.com/a b"
    assert attributes["url_sha256"] == hashlib.sha256(b"https://example.com/a\tb").hexdigest()
    description = _row(log, "tiingo.news:1", "news.description")[0]
    assert description.value == "Para one\n\nPara two tail  "
    assert dict(description.attributes)["sanitized"] == "true"
    assert dict(description.attributes)["description_sha256"] == (
        hashlib.sha256(vendor_description.encode()).hexdigest()
    )
    # The digest still covers the exact vendor text; tickers and tags holding a control
    # character are dropped (they can never become an entity).
    vendor = json.dumps(articles[0], sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    assert _row(log, "tiingo.news:1", "news.digest")[0].value == (
        hashlib.sha256(vendor.encode()).hexdigest()
    )
    assert _row(log, "tiingo.news:1", "news.tickers")[0].value == "syna"
    assert _row(log, "tiingo.news:1", "news.tags")[0].value == "Synthetic"
    # Newlines and tabs alone are kept and do not mark the row.
    plain = _row(log, "tiingo.news:2", "news.description")[0]
    assert plain.value == "Plain\n\twith newline and tab"
    assert "sanitized" not in dict(plain.attributes)
    assert "sanitized" not in dict(_row(log, "tiingo.news:3", "news.title")[0].attributes)
    # The stored text round-trips through the log file.
    assert DatedRowLog(log.path).visible(title.key).value == title.value


def test_overflowing_timestamps_are_unusable_not_crashes(tmp_path):
    retrieved = "2024-03-05T00:00:00Z"
    for text in (
        "9999-12-31T23:59:59-05:00",
        "9999-12-31T23:59:59.9999999Z",
        "9999-12-31T00:00:00Z",
    ):
        assert parse_vendor_instant(text) is None, text
    assert news_known_at(
        "9999-12-31T00:00:00Z", "2024-03-01T10:00:00Z", retrieved, lag_seconds=60
    ) == (
        "2024-03-01T10:01:00Z",
        "crawl_only",
    )
    with pytest.raises(ConnectorError, match="neither a valid"):
        news_known_at("9999-12-31T00:00:00Z", None, retrieved, lag_seconds=60)
    far = [_article(1, publishedDate="9999-12-31T23:59:59-05:00", crawlDate="2024-03-01T10:00:00Z")]
    report, log, _ = _ingest_news(_news(Feed(far))[0], tmp_path / "fallback", BY_SOURCE)
    assert report.status == "appended"
    assert dict(_row(log, "tiingo.news:1", "news.title")[0].attributes)["basis"] == "crawl_only"
    halting, _ = _news(Feed(far), policy=NewsPolicy(timestamp_errors="halt"))
    report, log, _ = _ingest_news(halting, tmp_path / "halt")
    assert report.status == "halted" and "malformed timestamp" in report.error
    with pytest.raises(ConnectorError, match="out of range"):
        eod_known_at("9999-12-31", retrieved, "next_day_0600_et")


# -- review regressions: requests and paging ----------------------------------------------


def test_a_run_that_cannot_fit_its_budget_is_refused_before_any_request(tmp_path):
    prices = Prices([_bar("2024-01-12")])
    eod, _ = _eod(prices, http=TiingoHttpConfig(max_requests_per_run=5))
    request = {"tickers": ["SYNA", "SYNB", "SYNC"], "include_meta": True}
    report, log, custody = _ingest_eod(eod, tmp_path / "eod", request)
    assert report.status == "halted" and "needs at least 6 requests" in report.error
    assert "narrow the request" in report.error
    assert prices.requests == [] and list(log.rows()) == [] and custody.index() == []

    feed = Feed([])
    news, _ = _news(feed, http=TiingoHttpConfig(max_requests_per_run=5))
    request = {"tickers": [f"SYN{i:02d}" for i in range(30)]}  # two batches
    window = {"start": "2024-03-01", "end": "2024-03-03"}  # three chunks
    report, _, _ = _ingest_news(news, tmp_path / "news", request, window=window)
    assert report.status == "halted" and "needs at least 6 requests" in report.error
    assert feed.requests == []
    # The default budget (40) cannot cover a 93-day firehose in one-day chunks.
    firehose, _ = _news(feed)
    window = {"start": "2024-01-01", "end": "2024-04-02"}
    report, _, _ = _ingest_news(firehose, tmp_path / "wide", {"firehose": True}, window=window)
    assert "needs at least 93 requests" in report.error and feed.requests == []

    # A reference past the kit's 2048-character limit is refused before any request too.
    sources = [f"{i:02d}" + "a" * 126 for i in range(20)]
    report, _, _ = _ingest_news(_news(feed)[0], tmp_path / "long", {"sources": sources})
    assert report.status == "halted" and "exceed 2048 characters" in report.error
    assert feed.requests == []


def test_retries_count_against_the_request_budget(tmp_path):
    seen: list[httpx.Request] = []

    def busy(request):
        seen.append(request)
        return httpx.Response(503)

    http = TiingoHttpConfig(max_requests_per_run=2, max_retries=3)
    report, log, custody = _ingest_news(_news(busy, http=http)[0], tmp_path)
    assert report.status == "halted" and "request budget for this run is spent" in report.error
    assert len(seen) == 2 and list(log.rows()) == [] and custody.index() == []


def test_429_and_5xx_share_the_retry_allowance(tmp_path):
    def scripted(*steps):
        seen: list[httpx.Request] = []

        def handler(request):
            seen.append(request)
            status, headers = steps[min(len(seen), len(steps)) - 1]
            if status == 200:
                return _first_page(request, [_article(1)])
            return httpx.Response(status, headers=headers)

        return handler, seen

    retry = {"Retry-After": "1"}
    cases = (
        # No retries allowed: a short Retry-After is not honoured.
        ("none", 0, [(429, {"Retry-After": "2"}), (200, {})], 1, "HTTP 429"),
        # The 5xx retry used the only attempt, so the 429 that follows halts.
        ("after5xx", 1, [(503, {}), (429, retry), (200, {})], 2, "HTTP 429"),
        # The 429 retry used the only attempt, so the 5xx that follows halts.
        ("after429", 1, [(429, retry), (503, {}), (200, {})], 2, "HTTP 503"),
    )
    for name, retries, steps, requests, message in cases:
        handler, seen = scripted(*steps)
        connector, _ = _news(handler, http=TiingoHttpConfig(max_retries=retries))
        report, log, _ = _ingest_news(connector, tmp_path / name)
        assert report.status == "halted" and message in report.error, name
        assert len(seen) == requests and list(log.rows()) == [], name


def test_a_short_news_page_is_confirmed_so_a_clamped_limit_cannot_truncate(tmp_path):
    articles = [_article(i) for i in range(1, 251)]
    clamped: list[httpx.Request] = []

    def clamps_to_100(request):
        clamped.append(request)
        offset = int(request.url.params["offset"])
        page = articles[offset : offset + min(100, int(request.url.params["limit"]))]
        return httpx.Response(200, content=json.dumps(page).encode())

    report, log, custody = _ingest_news(_news(clamps_to_100)[0], tmp_path / "clamped")
    assert report.status == "halted" and "more news after a short page" in report.error
    assert [r.url.params["offset"] for r in clamped] == ["0", "100"]
    # The pages read before the halt stay in custody; no row is written.
    assert list(log.rows()) == [] and len(custody.index()) == len(report.payloads) == 2
    # An honest short page is confirmed by one empty page and the ingest goes ahead.
    feed = Feed(articles)
    report, _, _ = _ingest_news(_news(feed)[0], tmp_path / "honest")
    assert report.status == "appended"
    assert [r.url.params["offset"] for r in feed.requests] == ["0", "250"]
    # An empty first page needs no confirmation; the check can be turned off.
    empty = Feed([])
    assert _ingest_news(_news(empty)[0], tmp_path / "empty")[0].status == "unchanged"
    assert len(empty.requests) == 1
    clamped.clear()
    trusting, _ = _news(clamps_to_100, policy=NewsPolicy(confirm_short_pages=False))
    assert _ingest_news(trusting, tmp_path / "off")[0].status == "appended"
    assert len(clamped) == 1
    with pytest.raises(ConnectorError, match="confirm_short_pages"):
        NewsPolicy(confirm_short_pages="yes")


def test_base_url_is_scheme_host_and_port_only():
    for bad in (
        "https://user:pw@api.tiingo.com",
        "https://api.tiingo.com/?token=abc",
        "https://api.tiingo.com?x=1",
        "https://api.tiingo.com/x#frag",
        "https://api.tiingo.com/v1",
        "https://[bad",
        "https://api.tiingo.com:99999",
        "https://api.tiingo.com:0",
        "https://api tiingo.com",
        "https://api.tiingo.com\n",
        "https://",
        "https://-bad-.example",
    ):
        with pytest.raises(ConnectorError, match="base_url") as refusal:
            TiingoHttpConfig(base_url=bad)
        assert "abc" not in str(refusal.value) and "pw" not in str(refusal.value), bad
    assert TiingoHttpConfig(base_url="https://API.Tiingo.com/").base_url == "https://api.tiingo.com"
    assert TiingoHttpConfig(base_url="https://localhost:8443").base_url == "https://localhost:8443"


# -- review regressions: integration ------------------------------------------------------


def test_the_entry_points_load_through_discover_connectors(monkeypatch):
    import tomllib

    project = tomllib.loads((TIINGO_SRC.parent / "pyproject.toml").read_text())
    group = connector_kit.CONNECTOR_ENTRY_POINT_GROUP
    points = project["project"]["entry-points"][group]

    def entry_points(name):
        return (
            [EntryPoint(key, value, name) for key, value in points.items()] if name == group else []
        )

    monkeypatch.setattr(connector_kit, "_entry_points", entry_points)
    found = {item.name: item for item in discover_connectors()}
    assert set(found) == {"tiingo_news", "tiingo_eod"}
    assert found["tiingo_news"].connector is TiingoNewsConnector
    assert found["tiingo_eod"].connector is TiingoEodConnector
    for item in found.values():
        assert item.error is None and item.connector.runnable()


def test_the_token_never_reaches_log_records(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    for name in ("httpx", "httpcore", "tessera_control", "tessera_connector_tiingo"):
        caplog.set_level(logging.DEBUG, logger=name)
    assert _ingest_news(_news(Feed([_article(1)]))[0], tmp_path / "n")[0].status == "appended"
    request = {"tickers": ["SYNA"], "include_meta": True}
    assert _ingest_eod(_eod(Prices([_bar("2024-01-12")]))[0], tmp_path / "e", request)[
        0
    ].status == ("appended")
    _ingest_news(_news(lambda r: httpx.Response(401, text=KEY))[0], tmp_path / "refused")
    assert "api.tiingo.com" in caplog.text  # httpx did log each request
    assert KEY not in caplog.text
    for record in caplog.records:
        assert KEY not in repr(record.args) and KEY not in record.getMessage()


def test_a_mid_run_failure_writes_no_rows_and_keeps_what_was_downloaded(tmp_path):
    served: list[httpx.Request] = []

    def second_page_fails(request):
        served.append(request)
        if request.url.params["offset"] == "0":
            return httpx.Response(200, content=json.dumps([_article(1)]).encode())
        return httpx.Response(500)

    connector, _ = _news(
        second_page_fails, http=TiingoHttpConfig(max_retries=0), policy=NewsPolicy(page_limit=1)
    )
    report, log, custody = _ingest_news(connector, tmp_path / "news")
    assert report.status == "halted" and "HTTP 500" in report.error and len(served) == 2
    [kept] = custody.index()  # the first page only
    assert list(log.rows()) == [] and json.loads(custody.read(kept["sha256"])) == [_article(1)]
    assert "halted_no_rows_written" in report.incidents

    def second_ticker_missing(request):
        if "synb" in request.url.path:
            return httpx.Response(404)
        return httpx.Response(200, content=json.dumps([_bar("2024-01-12")]).encode())

    report, log, custody = _ingest_eod(
        _eod(second_ticker_missing)[0], tmp_path / "eod", {"tickers": ["SYNA", "SYNB"]}
    )
    assert report.status == "halted" and "HTTP 404" in report.error
    assert list(log.rows()) == [] and custody.index()
    assert all("synb" not in entry["reference"].lower() for entry in custody.index())


def test_the_same_article_in_two_pages_or_batches_is_stored_once(tmp_path):
    for name, request in (("tickers", {"tickers": ["SYNA"]}), ("source", BY_SOURCE)):
        feed = Feed([_article(1), _article(2), _article(1)])
        connector, _ = _news(feed, policy=NewsPolicy(page_limit=2))
        report, log, _ = _ingest_news(connector, tmp_path / name, request, clock=Ticking())
        assert report.status == "appended", name
        retrieved = {p["retrieved_at"] for p in report.payloads}
        assert len(retrieved) == len(report.payloads) == 3, name  # two pages and a confirmation
        assert len(_row(log, "tiingo.news:1", "news.title")) == 1, name
        assert len(_row(log, "tiingo:SYNA", "news.mention", "1")) == 1, name
    # 26 tickers are two batches; each returns the same article.
    feed = Feed([_article(1)])
    request = {"tickers": [f"SYN{i:02d}" for i in range(26)]}
    report, log, _ = _ingest_news(_news(feed)[0], tmp_path / "batches", request, clock=Ticking())
    assert report.status == "appended" and len(feed.requests) == 4
    assert len(_row(log, "tiingo.news:1", "news.title")) == 1


def test_without_an_injected_client_one_is_built_without_redirects_and_closed(
    tmp_path, monkeypatch
):
    real = httpx.Client
    built: list[tuple[dict, httpx.Client]] = []
    feed = Feed([_article(1)])

    def factory(**options):
        client = real(transport=httpx.MockTransport(feed), **options)
        built.append((options, client))
        return client

    monkeypatch.setattr(httpx, "Client", factory)
    connector = TiingoNewsConnector(api_key=KEY, sleep=lambda s: None, monotonic=lambda: 0.0)
    report, _, _ = _ingest_news(connector, tmp_path)
    assert report.status == "appended" and len(feed.requests) == 2
    assert [options for options, _ in built] == [{"timeout": 30.0, "follow_redirects": False}]
    assert built[0][1].is_closed


def test_a_sub_second_kit_clock(tmp_path):
    at = "2026-11-25T12:00:00.5Z"
    report, log, _ = _ingest_news(_news(Feed([_article(1)]))[0], tmp_path / "n", clock=Clock(at))
    assert report.status == "appended"
    assert {p["retrieved_at"] for p in report.payloads} == {at}
    assert {r.known_at for r in log.rows()} == {at}  # stale and ticker-filtered: at download
    report, log, _ = _ingest_eod(
        _eod(Prices([_bar("2024-01-12")]))[0], tmp_path / "e", clock=Clock(at)
    )
    assert _row(log, "tiingo:SYNA", "close", "1d")[0].known_at == "2024-01-13T11:00:00Z"
    # A crawl instant later in the same second rounds up past the download: skipped.
    early = [_article(2, publishedDate=None, crawlDate="2026-11-25T12:00:00.2Z")]
    report, log, _ = _ingest_news(_news(Feed(early))[0], tmp_path / "s", BY_SOURCE, clock=Clock(at))
    assert report.status == "unchanged" and list(log.rows()) == []


def test_adjusted_values_are_checked_only_when_requested(tmp_path):
    bars = [_bar("2024-01-12", adjClose=-1.0)]
    report, log, _ = _ingest_eod(_eod(Prices(bars))[0], tmp_path / "raw")
    assert report.status == "appended"
    assert not [r for r in log.rows() if r.field.startswith("adj_")]
    request = {"tickers": ["SYNA"], "groups": ["raw", "adjusted"]}
    report, log, _ = _ingest_eod(_eod(Prices(bars))[0], tmp_path / "adj", request)
    assert report.status == "halted" and "non-positive adjClose" in report.error
