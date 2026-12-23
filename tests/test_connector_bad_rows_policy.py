"""Bad vendor rows halt by default and are skipped with a marker only when asked (P2-10);
EDGAR and Tiingo rows say what was cut, dropped or moved (P2-11, P1-03), and the news
preflight budgets for the requests a run really sends (P2-04). All data is synthetic."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
for name in ("edgar", "fred", "tiingo"):
    source = ROOT / "packages" / f"tessera-connector-{name}" / "src"
    if str(source) not in sys.path:
        sys.path.insert(0, str(source))

from tessera_connector_edgar import (  # noqa: E402
    EdgarCompanyFactsConnector,
    EdgarSubmissionsConnector,
)
from tessera_connector_edgar.filings import DOCUMENT_PATTERN, iter_filings  # noqa: E402
from tessera_connector_fred import FredAlfredConnector  # noqa: E402
from tessera_connector_tiingo import (  # noqa: E402
    EodPolicy,
    NewsPolicy,
    TiingoEodConnector,
    TiingoHttpConfig,
    TiingoNewsConnector,
)

from tessera_control.connector_kit import (  # noqa: E402
    ConnectorError,
    RawCustody,
    RawPayload,
    ingest,
    replay_ingest,
    validate_ingest,
)
from tessera_control.dated_rows import (  # noqa: E402
    MAX_ATTRIBUTE_TEXT,
    MAX_VALUE_TEXT,
    DatedRowLog,
)

NOW, LATER = "2026-11-25T12:00:00Z", "2026-11-26T12:00:00Z"
QUIET = {"sleep": lambda _seconds: None, "monotonic": lambda: 0.0}
SKIP = "skip_and_flag"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _client(reply):
    """A client whose every answer is ``reply(request)`` as JSON."""
    seen: list[httpx.Request] = []

    def handle(request):
        seen.append(request)
        return httpx.Response(200, content=json.dumps(reply(request)).encode())

    return httpx.Client(transport=httpx.MockTransport(handle)), seen


def _stores(root):
    return DatedRowLog(root / "l.jsonl"), RawCustody(root / "raw")


def _ingest(connector, request, stores, now=NOW):
    log, custody = stores
    return ingest(connector, request, log=log, custody=custody, clock=lambda: now)


def _attributes(row) -> dict[str, str]:
    return dict(row.attributes)


# -- FRED count -------------------------------------------------------------------------------

MISSING = object()
VINTAGE = {
    "realtime_start": "2024-01-26",
    "realtime_end": "9999-12-31",
    "date": "2024-01-01",
    "value": "100.0",
}


def _fred(count, *, on):
    def reply(request):
        kind = "dates" if request.url.path.endswith("vintagedates") else "observations"
        body = {"vintage_dates": ["2024-01-26"]} if kind == "dates" else {"observations": [VINTAGE]}
        value = count if kind == on else 1
        return body if value is MISSING else {**body, "count": value}

    client, seen = _client(reply)
    return FredAlfredConnector(api_key="0" * 32, client=client, **QUIET), seen


FRED = {"series_ids": ["SYNTH01"], "window": {"start": "2024-01-01", "end": "2024-06-30"}}


@pytest.mark.parametrize("on", ["observations", "dates"])
@pytest.mark.parametrize("count", [MISSING, None, "1", 1.0, True, -1], ids=repr)
def test_a_fred_page_without_a_usable_count_halts(tmp_path, on, count):
    connector, _ = _fred(count, on=on)
    stores = _stores(tmp_path)
    report = _ingest(connector, FRED, stores)
    assert report.status == "halted" and "missing or invalid count" in report.error, report.error
    assert len(stores[0]) == 0


def test_a_fred_page_with_its_count_is_stored(tmp_path):
    connector, _ = _fred(1, on="observations")
    assert _ingest(connector, FRED, _stores(tmp_path)).status == "appended"


# -- Tiingo EOD bad rows ------------------------------------------------------------------------


def _bar(day, **fields):
    bar = {"date": f"{day}T00:00:00.000Z", "open": 10.0, "high": 11.0, "low": 9.5, "close": 10.5}
    return {**bar, "volume": 1000, "divCash": 0.0, "splitFactor": 1.0, **fields}


def _eod(bars, **policy):
    client, _ = _client(lambda request: bars)
    return TiingoEodConnector(api_key="a1" * 20, client=client, policy=EodPolicy(**policy), **QUIET)


EOD = {"tickers": ["SYNA"], "window": {"start": "2024-01-01", "end": "2024-12-31"}}
BAD_BARS = {
    "low_above_high": (_bar("2024-01-03", low=20.0), "2024-01-03"),
    "non_positive_price": (_bar("2024-01-03", open=0), "2024-01-03"),
    "non_numeric": (_bar("2024-01-03", close="10"), "2024-01-03"),
    "outside_window": (_bar("2025-01-03"), "2025-01-03"),
    "not_ascending": (_bar("2024-01-02", close=10.6), "2024-01-02"),
    "bad_date": (_bar("2024-01-03", date="soon"), NOW[:10]),
    "impossible_date": (_bar("2024-02-31"), NOW[:10]),
    "not_an_object": (["a", "list"], NOW[:10]),
}


@pytest.mark.parametrize("code", sorted(BAD_BARS))
def test_a_bad_bar_halts_or_is_skipped_with_a_marker(tmp_path, code):
    bad, day = BAD_BARS[code]
    bars = [_bar("2024-01-02"), bad, _bar("2024-01-04")]
    stores = _stores(tmp_path / "halt")
    halted = _ingest(_eod(bars), EOD, stores)
    assert halted.status == "halted" and len(stores[0]) == 0

    stores = _stores(tmp_path / "skip")
    report = _ingest(_eod(bars, bad_rows=SKIP), EOD, stores)
    assert report.status == "appended", report.error
    rows = list(stores[0].rows())
    closes = {r.event_time[:10]: r.value for r in rows if r.field == "close"}
    assert closes == {"2024-01-02": 10.5, "2024-01-04": 10.5}  # nothing of the bad bar
    [marker] = [r for r in rows if r.field == "tiingo.eod.rejected"]
    assert marker.value == code and marker.entity == "tiingo:SYNA"
    assert marker.event_time[:10] == day and marker.known_at == NOW
    canonical = json.dumps(bad, sort_keys=True, separators=(",", ":"))
    assert _attributes(marker)["row_sha256"] == _sha(canonical)
    assert _attributes(marker)["reason"]
    # the same bad bar again is the same marker, not another row
    again = _ingest(_eod(bars, bad_rows=SKIP), EOD, stores)
    assert again.status == "unchanged", again.error


def test_two_bad_bars_of_one_day_have_their_own_markers(tmp_path):
    bars = [_bar("2024-01-03", low=20.0), _bar("2024-01-03", low=30.0)]
    stores = _stores(tmp_path)
    assert _ingest(_eod(bars, bad_rows=SKIP), EOD, stores).status == "appended"
    assert len([r for r in stores[0].rows() if r.field == "tiingo.eod.rejected"]) == 2


def test_a_broken_payload_halts_under_either_policy(tmp_path):
    for policy in ("halt", SKIP):
        report = _ingest(_eod({"detail": "x"}, bad_rows=policy), EOD, _stores(tmp_path / policy))
        assert report.status == "halted" and "not a list of bars" in report.error


@pytest.mark.parametrize("policy", [EodPolicy, NewsPolicy])
def test_the_policy_is_checked_and_public(policy):
    assert policy().bad_rows == "halt"
    with pytest.raises(ConnectorError, match="bad_rows"):
        policy(bad_rows="ignore")
    assert _eod([], bad_rows=SKIP).public_config()["bad_rows"] == SKIP


# -- Tiingo news --------------------------------------------------------------------------------

PUBLISHED = "2024-03-01T10:00:00Z"


def _article(article_id=1, **fields):
    article = {
        "id": article_id,
        "title": "Synthetic headline",
        "description": "Synthetic description",
        "url": f"https://example.com/{article_id}",
        "source": "example.com",
        "publishedDate": PUBLISHED,
        "crawlDate": "2024-03-01T10:05:00Z",
        "tickers": ["syna", "synb"],
        "tags": ["Synthetic"],
    }
    return {**article, **fields}


def _news(articles, *, http=None, **policy):
    client, seen = _client(lambda request: articles if request.url.params["offset"] == "0" else [])
    connector = TiingoNewsConnector(
        api_key="a1" * 20, client=client, policy=NewsPolicy(**policy), http=http, **QUIET
    )
    connector.seen = seen
    return connector


NEWS = {"sources": ["example.com"], "window": {"start": "2024-03-01", "end": "2024-03-01"}}


def _live(log):
    """``{(entity, field, dimension): row}`` of the rows visible now, retracted ones left out."""
    rows = [log.visible(key) for key in log.keys()]
    return {(r.entity, r.field, r.dimension): r for r in rows if not r.retracted}


@pytest.mark.parametrize(
    ("bad", "code"),
    [
        (_article(2, title=5), "title_not_text"),
        (_article(2, tickers="syna"), "tickers_not_a_list"),
        (_article(2, publishedDate=None, crawlDate=None), "no_timestamp"),
        (_article("two"), "bad_id"),
        (_article(2, description="\ud800"), "not_unicode"),
        ("text", "not_an_object"),
    ],
)
def test_a_bad_article_halts_or_is_skipped_with_a_marker(tmp_path, bad, code):
    stores = _stores(tmp_path / "halt")
    assert _ingest(_news([_article(), bad]), NEWS, stores).status == "halted"
    assert len(stores[0]) == 0
    stores = _stores(tmp_path / "skip")
    report = _ingest(_news([_article(), bad], bad_rows=SKIP), NEWS, stores)
    assert report.status == "appended", report.error
    rows = list(stores[0].rows())
    assert {r.entity for r in rows if r.field == "news.title"} == {"tiingo.news:1"}
    [marker] = [r for r in rows if r.field == "tiingo.news.rejected"]
    assert marker.value == code and marker.known_at == NOW
    named = isinstance(bad, dict) and bad["id"] == 2
    assert marker.entity == ("tiingo.news:2" if named else "tiingo.news")


def test_a_null_title_is_stored_empty_and_flagged(tmp_path):
    stores = _stores(tmp_path)
    assert _ingest(_news([_article(title=None)]), NEWS, stores).status == "appended"
    title = _live(stores[0])[("tiingo.news:1", "news.title", "")]
    assert title.value == "" and _attributes(title)["title_missing"] == "true"


def test_a_real_title_has_no_flag(tmp_path):
    stores = _stores(tmp_path)
    _ingest(_news([_article(title="")]), NEWS, stores)
    assert "title_missing" not in _attributes(_live(stores[0])[("tiingo.news:1", "news.title", "")])


@pytest.mark.parametrize("field", ["tickers", "tags"])
def test_a_long_list_is_cut_between_names_and_flagged(tmp_path, field):
    names = [f"syn{i:05d}" for i in range(1000)]
    stores = _stores(tmp_path)
    assert _ingest(_news([_article(**{field: names})]), NEWS, stores).status == "appended"
    row = _live(stores[0])[("tiingo.news:1", f"news.{field}", "")]
    kept = row.value.split("|")
    assert len(row.value) <= MAX_VALUE_TEXT and kept == names[: len(kept)]
    marks = _attributes(row)
    assert marks["truncated"] == "true" and marks["total"] == "1000"
    assert marks["full_sha256"] == _sha("|".join(names))
    # a list that fits has no marks
    other = _live(stores[0])[
        ("tiingo.news:1", "news.tags" if field == "tickers" else "news.tickers", "")
    ]
    assert "truncated" not in _attributes(other)


def _mentions(log):
    return sorted(e for (e, f, _), _r in _live(log).items() if f == "news.mention")


def test_a_new_crawl_date_does_not_count_an_article_twice(tmp_path):
    stores = _stores(tmp_path)
    _ingest(_news([_article()]), NEWS, stores)
    before = _live(stores[0])
    assert {r.event_time for r in before.values()} == {PUBLISHED}
    recrawled = _article(crawlDate="2024-03-01T18:00:00Z")
    report = _ingest(_news([recrawled]), NEWS, stores, LATER)
    assert report.status in ("appended", "unchanged"), report.error
    after = _live(stores[0])
    assert set(after) == set(before) and len(after) == len(_unique_keys(stores[0]))
    assert {r.event_time for r in after.values()} == {PUBLISHED}
    assert _mentions(stores[0]) == ["tiingo:SYNA", "tiingo:SYNB"]


def _unique_keys(log):
    return {(key[0], key[1], key[3]) for key in log.keys()}


def test_an_article_without_a_published_date_keeps_its_first_seen_time(tmp_path):
    stores = _stores(tmp_path)
    first = "2024-03-01T10:05:00Z"
    _ingest(_news([_article(publishedDate=None)]), NEWS, stores)
    again = _article(publishedDate=None, crawlDate="2024-03-01T18:00:00Z")
    assert _ingest(_news([again]), NEWS, stores, LATER).status in ("appended", "unchanged")
    assert {r.event_time for r in stores[0].rows()} == {first}
    assert len(stores[0].keys()) == len(_unique_keys(stores[0]))


def test_what_a_refresh_no_longer_shows_is_retracted_as_of_that_download(tmp_path):
    stores = _stores(tmp_path)
    _ingest(_news([_article(), _article(2)]), NEWS, stores)
    refreshed = _article(tickers=["syna"], tags=[], description=None)
    assert _ingest(_news([refreshed]), NEWS, stores, LATER).status == "appended"
    log = stores[0]
    live = _live(log)
    assert ("tiingo:SYNB", "news.mention", "1") not in live
    assert ("tiingo.news:1", "news.tags", "") not in live
    assert ("tiingo.news:1", "news.description", "") not in live
    assert live[("tiingo.news:1", "news.tickers", "")].value == "SYNA".lower()
    # an article this download does not show was not refreshed, so nothing of it goes
    assert ("tiingo:SYNB", "news.mention", "2") in live
    retracted = [r for r in log.rows() if r.retracted]
    assert len(retracted) == 3 and {r.known_at for r in retracted} == {LATER}
    assert {_attributes(r)["basis"] for r in retracted} == {"removed_on_refresh"}
    # as of the first download the mention was there: history is not rewritten
    key = next(k for k in log.keys() if k[0] == "tiingo:SYNB" and k[3] == "1")
    assert log.visible(key, NOW).retracted is False
    # refreshing again changes nothing, and a mention that comes back is live again
    assert _ingest(_news([refreshed]), NEWS, stores, "2026-11-27T12:00:00Z").status == "unchanged"
    assert _ingest(_news([_article()]), NEWS, stores, "2026-11-28T12:00:00Z").status == "appended"
    assert ("tiingo:SYNB", "news.mention", "1") in _live(log)


def test_a_dry_run_plans_the_retractions_and_a_replay_repeats_the_refresh(tmp_path):
    log, custody = _stores(tmp_path)
    _ingest(_news([_article()]), NEWS, (log, custody))
    refresh = _news([_article(tickers=["syna"])])
    size = len(log)
    checked = validate_ingest(refresh, NEWS, log=log, custody=custody, clock=lambda: LATER)
    assert checked.status == "validated", checked.error
    assert checked.plan["would_append"] >= 2  # the shorter ticker list and a retraction
    assert len(log) == size
    assert _ingest(refresh, NEWS, (log, custody), LATER).status == "appended"
    size = len(log)
    replayed = replay_ingest(refresh, log=log, custody=custody, clock=lambda: LATER)
    assert replayed.status == "unchanged", replayed.error
    assert len(log) == size


# -- the news preflight -------------------------------------------------------------------------


def _days(count):
    return {**NEWS, "window": {"start": "2024-03-01", "end": f"2024-03-{count:02d}"}}


@pytest.mark.parametrize(
    ("confirm", "retries", "needed"),
    [
        (True, 0, 20),  # 2 requests a slice
        (True, 3, 26),  # and 20 * 3 // 10 for retries
        (True, 5, 30),
        (False, 0, 10),
        (False, 3, 13),
    ],
)
def test_the_news_preflight_budgets_confirmations_and_retries(tmp_path, confirm, retries, needed):
    def run(budget, name):
        http = TiingoHttpConfig(max_requests_per_run=budget, max_retries=retries)
        connector = _news([_article()], http=http, confirm_short_pages=confirm)
        return connector, _ingest(connector, _days(10), _stores(tmp_path / name))

    connector, report = run(needed - 1, "short")
    assert report.status == "halted" and connector.seen == []
    assert "needs at least 10 requests" in report.error
    assert f"should budget {needed}" in report.error or needed == 10
    connector, report = run(needed, "enough")
    assert report.status == "appended", report.error
    assert len(connector.seen) == (20 if confirm else 10)


# -- EDGAR company facts --------------------------------------------------------------------------

EDGAR = {"user_agent": "Example admin@example.com", **QUIET}


def _facts(cik=100, **fact):
    fact = {"end": "2024-03-31", "val": 1, "accn": "0000000100-24-000001", "form": "10-Q"} | fact
    return {
        "cik": cik,
        "facts": {"us-gaap": {"Assets": {"units": {"USD": [{"filed": "2024-05-02", **fact}]}}}},
    }


def _company(body):
    return EdgarCompanyFactsConnector(client=_client(lambda request: body)[0], **EDGAR)


def test_company_facts_for_another_cik_halt(tmp_path):
    stores = _stores(tmp_path)
    report = _ingest(_company(_facts(cik=200)), {"ciks": [100]}, stores)
    assert report.status == "halted" and "for another CIK" in report.error
    assert len(stores[0]) == 0


@pytest.mark.parametrize(
    ("end", "flagged"),
    [("2024-03-31", False), ("2025-05-03", False), ("2025-05-04", True), ("2204-03-31", True)],
)
def test_a_period_end_long_after_the_filing_is_flagged_and_kept(tmp_path, end, flagged):
    stores = _stores(tmp_path)
    report = _ingest(_company(_facts(end=end)), {"ciks": [100]}, stores)
    assert report.status == "appended", report.error
    [row] = stores[0].rows()
    assert row.event_time[:10] == end
    flag = _attributes(row).get("end_after_filed_implausible")
    assert flag == ("true" if flagged else None)


# -- EDGAR filings --------------------------------------------------------------------------------


def _filing(document, **cells):
    table = {
        "accessionNumber": ["0000000100-24-000001"],
        "filingDate": ["2024-05-02"],
        "form": ["8-K"],
        "items": ["2.02"],
        "primaryDocument": [document],
    }
    return table | {name: [value] for name, value in cells.items()}


def _filing_attributes(table):
    connector = EdgarSubmissionsConnector(client=_client(lambda request: {})[0], **EDGAR)
    payload = RawPayload(
        "https://data.sec.gov/submissions/CIK0000000100-submissions-001.json",
        json.dumps(table).encode(),
        NOW,
        "application/json",
    )
    [row] = [o for o in connector.normalize(payload) if o.field == "edgar.filing"]
    return dict(row.attributes)


@pytest.mark.parametrize(
    "document",
    [
        "a8k.htm",
        "primary_doc.xml",
        "xslF345X05/wk-form4_1704236400.xml",
        "report.pdf",
        "a" * 251 + ".html",  # 256 characters
        "noextension",
        "v1..2.htm",
    ],
)
def test_a_usable_document_name_is_kept_as_it_is(document):
    attributes = _filing_attributes(_filing(document))
    assert attributes["primary_document"] == document
    assert not {k for k in attributes if k.startswith("primary_document_")}


@pytest.mark.parametrize(
    "document",
    [
        "../x.htm",
        "a/../x.htm",
        "a/..",
        "a/./x.htm",
        "/etc/x.htm",
        "a//x.htm",
        "a/",
        ".hidden.htm",
        "x.htm\n",
        "a b.htm",
        "a" * 257,
        "é.htm",
    ],
)
def test_an_unusable_document_name_is_marked_not_silently_dropped(document):
    assert DOCUMENT_PATTERN.match(document) is None
    attributes = _filing_attributes(_filing(document))
    assert "primary_document" not in attributes
    assert attributes["primary_document_dropped"] == "true"
    assert attributes["primary_document_sha256"] == _sha(document)


@pytest.mark.parametrize("document", ["", None])
def test_a_filing_without_a_document_has_no_marker(document):
    assert not {
        k for k in _filing_attributes(_filing(document)) if k.startswith("primary_document")
    }


def test_readers_that_download_the_document_still_get_web_page_names_only():
    rows = [
        next(iter(iter_filings([_filing(name)])))
        for name in ("a8k.htm", "xslF345X05/primary_doc.xml", "x.pdf")
    ]
    assert [row["document"] for row in rows] == ["a8k.htm", "", ""]
    assert [row["primary_document"] for row in rows] == [
        "a8k.htm",
        "xslF345X05/primary_doc.xml",
        "x.pdf",
    ]


def test_cut_cells_and_attributes_are_marked():
    items = ",".join(f"{i % 10}.{i:02d}" for i in range(99))
    table = _filing("a.htm", reportDate="2" * 65, items=items)
    attributes = _filing_attributes(table)
    assert len(attributes["report_date"]) == 64
    assert attributes["report_date_truncated"] == "true"
    assert len(attributes["items"]) == MAX_ATTRIBUTE_TEXT
    assert attributes["items_truncated"] == "true"
    whole = _filing_attributes(_filing("a.htm", reportDate="2024-04-30"))
    assert whole["report_date"] == "2024-04-30"
    assert not {k for k in whole if k.endswith("_truncated")}


def test_the_connector_versions_moved_with_their_rows():
    assert EdgarSubmissionsConnector.connector_version == "3"
    assert TiingoNewsConnector.connector_version == "2"
