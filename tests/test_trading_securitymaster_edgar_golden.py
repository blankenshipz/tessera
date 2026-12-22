"""The security master's EDGAR filings connector is unchanged by the shared reader (change 5).

Golden values computed from the synthetic fixtures (secmaster_fixture.py) before the
connector moved onto ``tessera_connector_edgar.filings``: connector id, version, public
config (hashed into the stored ``config_digest``), request schema, and every payload and
observation for the fixture filers, with and without an older submissions page. No network.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json

import httpx
from secmaster_fixture import EDGAR_AT, FILERS, USER_AGENT, Clock, edgar_transport, submissions

from tessera_control.connector_kit import FetchContext

OLDER_PAGE = "CIK0001000001-submissions-001.json"
OLDER_ROWS = {
    "accessionNumber": ["0001000001-10-000001", "0001000001-10-000002", "0001000001-10-000003"],
    "filingDate": ["2010-03-01", "2010-05-03", "2010-06-01"],
    "form": ["10-K", "8-K", "8-K"],
    "items": ["", "2.02,9.01", "1.01,9.01"],
    "primaryDocument": ["annual.htm", "results.htm", "deal.htm"],
}

GOLDEN_PUBLIC_CONFIG = {
    "base_url": "https://data.sec.gov",
    "endpoints": ["submissions", "files/company_tickers.json", "Archives/edgar/data"],
    "min_interval_seconds": 0.12,
    "www_base_url": "https://www.sec.gov",
}
GOLDEN_FIXTURE_DIGEST = "768705f295f1a15ed6d31a2926e11bc526d628eaabc852e79cc1f577ddbb6be4"
GOLDEN_OLDER_PAGE_DIGEST = "7e1ddd3f94b69aca7edf8b2c3366d194724d2ed9c0e6ea85b9d713c2396eae24"


def _older_page_transport() -> httpx.MockTransport:
    inner = edgar_transport()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/submissions/{OLDER_PAGE}":
            return httpx.Response(200, json=OLDER_ROWS)
        if path == "/submissions/CIK0001000001.json":
            document = submissions(1000001)
            document["filings"]["files"] = [{"name": OLDER_PAGE, "filingCount": 3}]
            return httpx.Response(200, json=document)
        if path == "/Archives/edgar/data/1000001/000100000110000003/deal.htm":
            return httpx.Response(200, text="<p>A synthetic agreement with no terms.</p>")
        return inner.handle_request(request)

    return httpx.MockTransport(handler)


def _run(transport: httpx.MockTransport, request: dict) -> dict:
    from tessera_trading_securitymaster import EdgarFilingsConnector

    connector = EdgarFilingsConnector(
        user_agent=USER_AGENT, client=httpx.Client(transport=transport), sleep=lambda s: None
    )
    payloads = list(connector.fetch(request, FetchContext(Clock(EDGAR_AT))))
    return {
        "payloads": [
            [p.reference, p.media_type, p.retrieved_at, hashlib.sha256(p.content).hexdigest()]
            for p in payloads
        ],
        "observations": [dataclasses.asdict(o) for p in payloads for o in connector.normalize(p)],
    }


def _digest(value: dict) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), default=list)
    return hashlib.sha256(text.encode()).hexdigest()


def test_identity_config_and_request_model_are_unchanged():
    from tessera_trading_securitymaster import EDGAR_CONNECTOR_ID, EdgarFilingsConnector
    from tessera_trading_securitymaster.edgar import EdgarFilingsRequest

    assert EdgarFilingsConnector.__name__ == "EdgarFilingsConnector"
    assert EdgarFilingsConnector.connector_id == EDGAR_CONNECTOR_ID == "trading.secmaster.edgar"
    assert EdgarFilingsConnector.connector_version == "1"
    assert EdgarFilingsConnector.licence_label == "us-gov-public"
    assert EdgarFilingsConnector.request_model is EdgarFilingsRequest
    connector = EdgarFilingsConnector(user_agent=USER_AGENT)
    assert dict(connector.public_config()) == GOLDEN_PUBLIC_CONFIG
    assert EdgarFilingsRequest.model_json_schema()["properties"] == {
        "ciks": {
            "items": {"type": "integer"},
            "maxItems": 200,
            "minItems": 1,
            "title": "Ciks",
            "type": "array",
        },
        "include_company_tickers": {
            "default": True,
            "title": "Include Company Tickers",
            "type": "boolean",
        },
        "include_older_pages": {"default": True, "title": "Include Older Pages", "type": "boolean"},
        "documents": {"default": False, "title": "Documents", "type": "boolean"},
        "max_documents": {
            "default": 50,
            "maximum": 200,
            "minimum": 0,
            "title": "Max Documents",
            "type": "integer",
        },
    }


def test_fixture_payloads_and_observations_are_unchanged():
    result = _run(edgar_transport(), {"ciks": sorted(FILERS), "documents": True})
    assert result["observations"]
    assert _digest(result) == GOLDEN_FIXTURE_DIGEST


def test_older_page_payloads_and_observations_are_unchanged():
    result = _run(_older_page_transport(), {"ciks": [1000001], "documents": True})
    references = [p[0] for p in result["payloads"]]
    assert f"https://data.sec.gov/submissions/{OLDER_PAGE}" in references
    kept = {o["dimension"] for o in result["observations"] if o["field"] == "edgar.filing"}
    assert "0001000001-10-000003" in kept and "0001000001-10-000002" not in kept
    assert _digest(result) == GOLDEN_OLDER_PAGE_DIGEST


def test_a_document_url_is_one_path_segment_and_an_unusable_name_builds_none():
    longest = "a" * 250 + ".html"  # 255 characters
    unusable = ["../x.htm", "x.htm\n", "xslF345X05/primary_doc.xml"]
    documents = [longest, *unusable]
    size = len(documents)
    rows = {
        "accessionNumber": [f"0001000001-10-{i:06d}" for i in range(size)],
        "filingDate": ["2010-06-01"] * size,
        "form": ["8-K"] * size,
        "items": ["1.01"] * size,
        "primaryDocument": documents,
    }
    archives: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/submissions/CIK0001000001.json":
            document = submissions(1000001)
            document["filings"] = {"recent": rows, "files": []}
            return httpx.Response(200, json=document)
        archives.append(request.url.raw_path.decode())
        return httpx.Response(200, text="<p>A synthetic agreement with no terms.</p>")

    request = {"ciks": [1000001], "documents": True, "include_company_tickers": False}
    result = _run(httpx.MockTransport(handler), request)
    assert archives == [f"/Archives/edgar/data/1000001/000100000110000000/{longest}"]
    kept = {o["dimension"] for o in result["observations"] if o["field"] == "edgar.filing"}
    assert kept == set(rows["accessionNumber"])  # every filing's row is still emitted


def test_old_import_paths_are_the_same_objects():
    import tessera_connector_edgar
    import tessera_trading_securitymaster
    from tessera_connector_edgar import EdgarCompanyFactsConnector, filing_known_at
    from tessera_trading_securitymaster import edgar

    assert tessera_trading_securitymaster.EdgarFilingsConnector is edgar.EdgarFilingsConnector
    assert EdgarCompanyFactsConnector is tessera_connector_edgar.EdgarCompanyFactsConnector
    assert filing_known_at is tessera_connector_edgar.filing_known_at
    assert edgar.filing_known_at is filing_known_at
    assert issubclass(edgar.EdgarFilingsConnector, EdgarCompanyFactsConnector)
    for name in (
        "EdgarFilingsRequest",
        "keep_filing",
        "ENDING_FORMS",
        "EIGHT_K_ITEMS",
        "DOCUMENT_FORMS",
        "DEFAULT_WWW_URL",
        "MAX_CIKS",
        "MAX_PAGES_PER_CIK",
        "MAX_DOCUMENTS",
        "_cik",
        "_items",
        "_json",
        "_filings",
        "_ACCESSION",
        "_PAGE",
        "_DOC",
        "_DATE",
    ):
        assert hasattr(edgar, name), name
