"""Tiingo news custody attribute and deterministic entity linking (WS-E, spec section 5.3).
Synthetic articles and aliases; no network."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-connector-tiingo" / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from tessera_connector_tiingo import (  # noqa: E402
    AliasRow,
    ArticleRow,
    LinkingError,
    NewsPolicy,
    lexicon_digest,
    link,
    linker_version,
)
from test_connector_tiingo import (  # noqa: E402
    BY_SOURCE,
    TIINGO_SRC,
    Clock,
    Feed,
    _article,
    _ingest_news,
    _news,
)

STALE = [_article(1, crawlDate="2024-03-01T10:05:00Z")]
FRESH = "2024-03-01T12:00:00Z"
TEXT = {"news.title", "news.description", "news.digest"}
TAGS = {"news.tickers", "news.tags", "news.mention"}
AT = "2024-03-01T10:05:00Z"
LATER = "2024-04-01T00:00:00Z"


def _custody(tmp_path, request, *, policy=None, now=None):
    options = {} if now is None else {"clock": Clock(now)}
    connector, _ = _news(Feed(STALE), **({} if policy is None else {"policy": policy}))
    report, log, _ = _ingest_news(connector, tmp_path, request, **options)
    assert report.status == "appended", report.error
    found = {row.field: (dict(row.attributes)["custody"], row.known_at) for row in log.rows()}
    assert set(found) == TEXT | TAGS
    return found


@pytest.mark.parametrize("request_", [BY_SOURCE, {"tickers": ["SYNA"]}, {"firehose": True}])
def test_a_fresh_article_is_pit_clean(tmp_path, request_):
    assert set(_custody(tmp_path, request_, now=FRESH).values()) == {("pit_clean", AT)}


@pytest.mark.parametrize("request_", [BY_SOURCE, {"firehose": True}])
def test_a_stale_articles_tags_are_a_backfill_and_its_text_is_not(tmp_path, request_):
    found = _custody(tmp_path, request_)
    assert {found[name] for name in TEXT} == {("pit_clean", AT)}
    assert {found[name][0] for name in TAGS} == {"tag_backfill"}
    assert all(found[name][1] > AT for name in TAGS)


@pytest.mark.parametrize("request_", [{"tickers": ["SYNA"]}, {"tags": ["Synthetic"]}])
def test_every_row_of_a_filtered_stale_article_is_a_filter_backfill(tmp_path, request_):
    found = _custody(tmp_path, request_)
    assert {custody for custody, _ in found.values()} == {"filter_backfill"}
    assert all(known > AT for _, known in found.values())


@pytest.mark.parametrize("now", [FRESH, None])
def test_the_trust_vendor_policy_is_vendor_asserted(tmp_path, now):
    policy = NewsPolicy(tagging_basis="trust_vendor")
    found = _custody(tmp_path, {"tickers": ["SYNA"]}, policy=policy, now=now)
    assert set(found.values()) == {("vendor_asserted", AT)}


# -- linking -------------------------------------------------------------------------------


def _text(value, field="news.title", known_at=AT, entity="tiingo.news:1", **extra):
    return ArticleRow(entity, field, value, known_at, **extra)


def _name(alias="Example Widgets", security="sm_a", known_at="2020-01-01T00:00:00Z", **extra):
    return AliasRow(alias, security, known_at, **extra)


def test_a_links_known_at_is_the_later_of_article_and_alias():
    article = [_text("EXAMPLE widgets, Inc. reports")]
    early = _name()
    assert link(article, [early], LATER) == [
        {
            "article_entity": "tiingo.news:1",
            "security_entity": "sm_a",
            "known_at": AT,
            "score": 1.0,
            "linker_version": linker_version([early]),
        }
    ]
    [late] = link(article, [_name(known_at="2024-03-15T00:00:00Z")], LATER)
    assert late["known_at"] == "2024-03-15T00:00:00Z"


def test_a_future_alias_or_article_yields_no_link():
    article, alias = [_text("Example Widgets")], [_name(known_at="2024-03-15T00:00:00Z")]
    assert link(article, alias, "2024-03-14T23:59:59Z") == []
    assert len(link(article, alias, "2024-03-15T00:00:00Z")) == 1
    assert link(article, [_name()], "2024-03-01T10:04:59Z") == []


def test_only_visible_releases_of_text_and_alias_count():
    edited = [_text("Example Widgets"), _text("Another firm", known_at="2024-03-10T00:00:00Z")]
    assert len(link(edited, [_name()], "2024-03-09T00:00:00Z")) == 1
    assert link(edited, [_name()], LATER) == []
    withdrawn = [_name(), _name(known_at="2024-03-10T00:00:00Z", active=False)]
    assert len(link(edited[:1], withdrawn, "2024-03-09T00:00:00Z")) == 1
    assert link(edited[:1], withdrawn, LATER) == []
    gone = [edited[0], _text(None, known_at="2024-03-10T00:00:00Z", retracted=True)]
    assert link(gone, [_name()], LATER) == []


def test_matching_is_whole_words_and_scores_the_best_field():
    aliases = [_name("CAT", "sm_cat", case_sensitive=True), _name("Acme", "sm_acme", weight=0.5)]
    rows = [
        _text("The cat sat; Acmeology"),
        _text("CAT and ACME", "news.description"),
        _text("f" * 64, "news.digest"),
        _text("CAT", "news.tickers"),  # vendor tags are never read
    ]
    links = link(rows, aliases, LATER)
    assert [(item["security_entity"], item["score"]) for item in links] == [
        ("sm_acme", 0.25),
        ("sm_cat", 0.5),
    ]


def test_output_is_deterministic_for_a_pinned_lexicon():
    aliases = [_name(), _name("Widgets", "sm_b"), _name("Example Widgets", "sm_c")]
    rows = [
        _text("Example Widgets", entity=f"tiingo.news:{i}", field=name)
        for i in range(3)
        for name in ("news.title", "news.description")
    ]
    expected = link(rows, aliases, LATER)
    assert len(expected) == 9
    assert link(rows[::-1], aliases[::-1] + aliases, LATER) == expected
    assert lexicon_digest(aliases) == lexicon_digest(aliases[::-1])
    assert lexicon_digest(aliases) != lexicon_digest(aliases[:2])
    as_mappings = [{**vars(alias)} for alias in aliases]
    assert link([{**vars(row)} for row in rows], as_mappings, LATER) == expected


def test_conflicting_or_malformed_rows_are_refused():
    with pytest.raises(LinkingError, match="two different rows"):
        link([], [_name(), _name(active=False)], LATER)
    with pytest.raises(LinkingError, match="two different values"):
        link([_text("a"), _text("b")], [_name()], LATER)
    for bad in (_name("!!"), _name(weight=0), _name(known_at="yesterday"), _name(security="")):
        with pytest.raises(LinkingError):
            link([], [bad], LATER)


def test_connector_rows_link_directly(tmp_path):
    _, log, _ = _ingest_news(_news(Feed(STALE))[0], tmp_path, BY_SOURCE)
    [found] = link(log.rows(), [_name("Synthetic headline")], LATER)
    assert (found["article_entity"], found["known_at"]) == ("tiingo.news:1", AT)


def test_the_linker_imports_only_the_standard_library_and_the_dated_row_contract():
    source = (TIINGO_SRC / "tessera_connector_tiingo" / "linking.py").read_text("utf-8")
    modules = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules |= {name.name for name in node.names}
        elif isinstance(node, ast.ImportFrom):
            modules.add("." * node.level + (node.module or ""))
    third_party = {m for m in modules if m.split(".")[0] not in sys.stdlib_module_names}
    assert third_party == {"tessera_control.dated_rows"}
    assert not modules & {"socket", "http.client", "urllib.request"}
