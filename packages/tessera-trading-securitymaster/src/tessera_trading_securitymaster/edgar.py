"""EDGAR filer history for the security master (public SEC data, no key).

Builder input from the SEC's own JSON and filing documents, through the public EDGAR
connector's fair-access rules (a User-Agent with a contact email, at most 10 requests per
second, ``httpx`` injectable so tests never touch the network):

* ``https://www.sec.gov/files/company_tickers.json``: today's ticker -> CIK map (current
  only, so ``known_at`` = download time; it never says who held a ticker in the past);
* ``https://data.sec.gov/submissions/CIK##########.json`` and its older pages: the filer's
  name, former names, tickers, exchanges and filing list (form, items, filing date,
  accession, primary document);
* per submissions page, the filer's *filing span* over every form (not only the kept ones):
  first and last filing date, periodic-report and fund-form counts, and how many older
  pages the main file lists, so the resolver can check a vendor span against it
  (``identity.py``);
* optionally, the primary documents of the filings that explain an ending (8-K items
  1.01/1.03/2.01/3.01, DEFM14A, S-4, 10-12B/G, SC TO-T), read for deal terms (``terms.py``).

A filing's ``known_at`` is ``filing_known_at`` from the EDGAR connector: the next New York
midnight after the filing date (or the download time when earlier), never the acceptance
timestamp, whose zone EDGAR does not state reliably.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator, Mapping
from typing import Any, ClassVar
from urllib.parse import parse_qs, urlencode

import httpx
from pydantic import BaseModel, ConfigDict, Field
from tessera_connector_edgar import EdgarCompanyFactsConnector, filing_known_at

from tessera_control.connector_kit import (
    ConnectorError,
    ConnectorLimits,
    FetchContext,
    Observation,
    RawPayload,
)

from ._scope import DATA_CLASS, EDGAR_CONNECTOR_ID, MODULE_SCOPE, day_time, require_trading_scope
from .identity import FUND_FORMS, PERIODIC_FORMS
from .terms import html_to_text, parse_terms

DEFAULT_WWW_URL = "https://www.sec.gov"
MAX_CIKS = 200
MAX_PAGES_PER_CIK = 20
MAX_DOCUMENTS = 200
# Forms kept as filing rows. 8-Ks only with the items below.
ENDING_FORMS = frozenset(
    {
        "25",
        "25-NSE",
        "15-12B",
        "15-12G",
        "15-15D",
        "15F-12B",
        "15F-12G",
        "15F-15D",
        "8-K",
        "8-K/A",
        "DEFM14A",
        "DEFM14C",
        "S-4",
        "S-4/A",
        "SC TO-T",
        "10-12B",
        "10-12B/A",
        "10-12G",
        "10-12G/A",
    }
)
EIGHT_K_ITEMS = frozenset({"1.01", "1.03", "2.01", "3.01", "5.01"})
DOCUMENT_FORMS = frozenset(
    {"8-K", "8-K/A", "DEFM14A", "DEFM14C", "S-4", "S-4/A", "SC TO-T", "10-12B", "10-12G"}
)
_ACCESSION = re.compile(r"^[0-9]{10}-[0-9]{2}-[0-9]{6}$")
_PAGE = re.compile(r"^CIK[0-9]{10}-submissions-[0-9]{3}\.json$")
_DOC = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.(htm|html|txt)$")
_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


class EdgarFilingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    ciks: list[int] = Field(min_length=1, max_length=MAX_CIKS)
    include_company_tickers: bool = True
    include_older_pages: bool = True
    documents: bool = False
    max_documents: int = Field(default=50, ge=0, le=MAX_DOCUMENTS)


def _cik(value: Any) -> int:
    try:
        number = int(str(value).strip().removeprefix("CIK"))
    except (TypeError, ValueError):
        raise ConnectorError(f"{value!r} is not a CIK") from None
    if not 0 < number < 10**10:
        raise ConnectorError(f"{value!r} is not a CIK")
    return number


def _items(text: Any) -> tuple[str, ...]:
    if not isinstance(text, str) or not text:
        return ()
    return tuple(sorted({part.strip() for part in text.split(",") if part.strip()}))


def keep_filing(form: str, items: tuple[str, ...]) -> bool:
    if form not in ENDING_FORMS:
        return False
    if form in ("8-K", "8-K/A"):
        return bool(EIGHT_K_ITEMS.intersection(items))
    return True


class EdgarFilingsConnector(EdgarCompanyFactsConnector):
    connector_id = EDGAR_CONNECTOR_ID
    connector_version = "1"
    licence_label = "us-gov-public"
    known_at_basis = "source"
    request_model = EdgarFilingsRequest
    limits = ConnectorLimits(max_runs_per_day=8, max_window_days=36600, cost_cents_per_run=0)
    module_scope: ClassVar[str] = MODULE_SCOPE
    data_class: ClassVar[str] = DATA_CLASS

    @classmethod
    def from_operator(cls, settings: Mapping[str, Any], secrets: Mapping[str, str]):
        require_trading_scope()
        return cls(user_agent=str(settings.get("user_agent", "")))

    def __init__(self, *, www_base_url: str = DEFAULT_WWW_URL, **options: Any):
        super().__init__(**options)
        if not www_base_url.startswith("https://"):
            raise ConnectorError("www_base_url must be https")
        self.www_base_url = www_base_url.rstrip("/")

    def public_config(self) -> Mapping[str, Any]:
        return {
            "base_url": self.base_url,
            "endpoints": ["submissions", "files/company_tickers.json", "Archives/edgar/data"],
            "min_interval_seconds": self.min_interval_seconds,
            "www_base_url": self.www_base_url,
        }

    # -- fetch -------------------------------------------------------------------------

    def fetch(self, request: Mapping[str, Any], context: FetchContext) -> Iterable[RawPayload]:
        try:
            parsed = EdgarFilingsRequest.model_validate(
                {k: v for k, v in request.items() if k != "window"}
            )
        except ValueError:
            raise ConnectorError("the EDGAR filings request is invalid") from None
        client = self._client or httpx.Client(timeout=self.timeout_seconds)
        try:
            if parsed.include_company_tickers:
                url = f"{self.www_base_url}/files/company_tickers.json"
                yield RawPayload(url, self._get(client, url), context.now(), "application/json")
            wanted: list[tuple[int, dict[str, str]]] = []
            for raw_cik in dict.fromkeys(parsed.ciks):
                number = _cik(raw_cik)
                url = f"{self.base_url}/submissions/CIK{number:010d}.json"
                content = self._get(client, url)
                yield RawPayload(url, content, context.now(), "application/json")
                document = _json(content, url)
                tables = [document.get("filings", {}).get("recent", {})]
                if parsed.include_older_pages:
                    pages = document.get("filings", {}).get("files", []) or []
                    for page in pages[:MAX_PAGES_PER_CIK]:
                        name = page.get("name") if isinstance(page, dict) else None
                        if not isinstance(name, str) or not _PAGE.match(name):
                            raise ConnectorError("unexpected submissions page name")
                        page_url = f"{self.base_url}/submissions/{name}"
                        page_content = self._get(client, page_url)
                        yield RawPayload(page_url, page_content, context.now(), "application/json")
                        tables.append(_json(page_content, page_url))
                if parsed.documents:
                    for filing in _filings(tables):
                        if filing["form"] in DOCUMENT_FORMS and filing["document"]:
                            wanted.append((number, filing))
            wanted.sort(key=lambda item: (item[1]["filed"], item[1]["accession"]), reverse=True)
            for number, filing in wanted[: parsed.max_documents]:
                folder = filing["accession"].replace("-", "")
                url = (
                    f"{self.www_base_url}/Archives/edgar/data/{number}/{folder}/"
                    f"{filing['document']}"
                )
                fragment = urlencode(
                    {
                        "accession": filing["accession"],
                        "cik": f"{number:010d}",
                        "filed": filing["filed"],
                        "form": filing["form"],
                    }
                )
                yield RawPayload(
                    f"{url}#{fragment}", self._get(client, url), context.now(), "text/html"
                )
        finally:
            if self._client is None:
                client.close()

    def _get(self, client: httpx.Client, url: str) -> bytes:
        if self._last_request is not None:
            wait = self.min_interval_seconds - (self._monotonic() - self._last_request)
            if wait > 0:
                self._sleep(wait)
        self._last_request = self._monotonic()
        accept = "application/json" if url.endswith(".json") else "text/html, text/plain"
        headers = {
            "User-Agent": self.user_agent,
            "Accept": accept,
            "Accept-Encoding": "gzip, deflate",
        }
        try:
            response = client.get(url, headers=headers, timeout=self.timeout_seconds)
        except httpx.HTTPError as failure:
            raise ConnectorError(f"EDGAR request failed: {type(failure).__name__}") from None
        if response.status_code in (403, 429):
            raise ConnectorError(
                f"EDGAR refused the request ({response.status_code}); check the User-Agent "
                "and slow down (SEC fair access)"
            )
        if response.status_code != 200:
            raise ConnectorError(f"EDGAR returned HTTP {response.status_code} for {url}")
        if len(response.content) > self.max_bytes:
            raise ConnectorError(f"EDGAR response is larger than {self.max_bytes} bytes")
        return response.content

    # -- normalize ---------------------------------------------------------------------

    def normalize(self, payload: RawPayload) -> Iterable[Observation]:
        reference = payload.reference
        if reference.endswith("/files/company_tickers.json"):
            yield from _ticker_facts(payload)
        elif "/submissions/" in reference and reference.endswith(".json"):
            yield from _submission_facts(payload)
        elif "/Archives/edgar/data/" in reference and "#" in reference:
            yield from _document_facts(payload)
        else:
            raise ConnectorError("unexpected EDGAR payload reference")


def _json(content: bytes, where: str) -> dict[str, Any]:
    try:
        document = json.loads(content)
    except ValueError:
        raise ConnectorError(f"{where}: not JSON") from None
    if not isinstance(document, dict):
        raise ConnectorError(f"{where}: not a JSON object")
    return document


def _filings(tables: Iterable[Mapping[str, Any]]) -> Iterator[dict[str, Any]]:
    """Rows of the column-oriented filings tables, only the forms kept."""
    for table in tables:
        if not table:
            continue
        columns = ("accessionNumber", "filingDate", "form")
        if not all(isinstance(table.get(c), list) for c in columns):
            raise ConnectorError("a submissions filings table lacks its columns")
        size = len(table["accessionNumber"])
        for column in (*columns, "items", "primaryDocument"):
            if column in table and len(table[column]) != size:
                raise ConnectorError("a submissions filings table has ragged columns")
        for i in range(size):
            form = str(table["form"][i])
            items = _items((table.get("items") or [""] * size)[i])
            if not keep_filing(form, items):
                continue
            accession, filed = str(table["accessionNumber"][i]), str(table["filingDate"][i])
            if not _ACCESSION.match(accession) or not _DATE.match(filed):
                raise ConnectorError("a submissions filing has a bad accession or date")
            document = str((table.get("primaryDocument") or [""] * size)[i] or "")
            yield {
                "accession": accession,
                "document": document if _DOC.match(document) else "",
                "filed": filed,
                "form": form,
                "items": items,
            }


def _base_form(form: str) -> str:
    return form.removesuffix("/A")


def _span(tables: Iterable[Mapping[str, Any]], pages_expected: int | None) -> dict | None:
    """First/last filing date and form-family counts over every row of a page."""
    dates: list[str] = []
    periodic: list[str] = []
    fund = 0
    for table in tables:
        if not table or not isinstance(table.get("filingDate"), list):
            continue
        forms = table.get("form") or [""] * len(table["filingDate"])
        for filed, form in zip(table["filingDate"], forms, strict=False):
            filed = str(filed)
            if not _DATE.match(filed):
                continue
            dates.append(filed)
            base = _base_form(str(form))
            if base in PERIODIC_FORMS:
                periodic.append(filed)
            elif base in FUND_FORMS:
                fund += 1
    if not dates and pages_expected is None:
        return None
    return {
        "filings": len(dates),
        "first_filed": min(dates) if dates else None,
        "fund_forms": fund,
        "last_filed": max(dates) if dates else None,
        "last_periodic": max(periodic) if periodic else None,
        "pages_expected": pages_expected,
        "periodic_forms": len(periodic),
    }


def _attrs(cite: str, **extra: str) -> tuple[tuple[str, str], ...]:
    pairs = {"cite": cite, "confidence": "high", "source": "sec.edgar", **extra}
    return tuple(sorted((k, v[:256]) for k, v in pairs.items() if v))


def _ticker_facts(payload: RawPayload) -> Iterator[Observation]:
    document = _json(payload.content, "company_tickers.json")
    stamp = day_time(payload.retrieved_at[:10])
    for row in document.values():
        if not isinstance(row, dict):
            raise ConnectorError("company_tickers.json has a non-object row")
        ticker, cik = str(row.get("ticker", "")).upper(), _cik(row.get("cik_str"))
        if not re.match(r"^[A-Z0-9][A-Z0-9.\-]{0,31}$", ticker):
            continue
        yield Observation(
            f"sec-ticker:{ticker}",
            "edgar.ticker_cik",
            stamp,
            f"{cik:010d}",
            source_known_at=payload.retrieved_at,
            attributes=_attrs("sec:files/company_tickers.json", title=str(row.get("title", ""))),
        )


def _submission_facts(payload: RawPayload) -> Iterator[Observation]:
    document = _json(payload.content, payload.reference)
    name = payload.reference.rsplit("/", 1)[-1]
    match = re.match(r"^CIK([0-9]{10})", name)
    if match is None:
        raise ConnectorError("a submissions reference does not name a CIK")
    cik = match.group(1)
    entity = f"sec-cik:{cik}"
    cite = f"sec:submissions/{name}"
    retrieved = payload.retrieved_at
    stamp = day_time(retrieved[:10])
    if "filings" in document:  # the main file: current facts plus the recent table
        if _cik(document.get("cik")) != int(cik):
            raise ConnectorError("the submissions file is for another CIK")
        current = {
            "edgar.name": document.get("name") or "",
            "edgar.tickers": "|".join(str(t) for t in document.get("tickers") or []),
            "edgar.exchanges": "|".join(str(e) for e in document.get("exchanges") or [] if e),
            "edgar.entity_type": document.get("entityType") or "",
        }
        for field, value in current.items():
            if value:
                yield Observation(
                    entity,
                    field,
                    stamp,
                    str(value)[:4096],
                    source_known_at=retrieved,
                    attributes=_attrs(cite),
                )
        for former in document.get("formerNames") or []:
            since = str(former.get("from", ""))[:10]
            if _DATE.match(since) and former.get("name"):
                yield Observation(
                    entity,
                    "edgar.former_name",
                    day_time(since),
                    str(former["name"])[:4096],
                    source_known_at=retrieved,
                    attributes=_attrs(cite, until=str(former.get("to", ""))[:10]),
                )
        tables = [document["filings"].get("recent", {})]
        pages_expected: int | None = len(document["filings"].get("files") or [])
    else:
        tables = [document]
        pages_expected = None
    span = _span(tables, pages_expected)
    if span is not None:
        yield Observation(
            entity,
            "edgar.filing_span",
            stamp,
            json.dumps(span, sort_keys=True, separators=(",", ":")),
            dimension=name,
            source_known_at=retrieved,
            attributes=_attrs(cite),
        )
    for filing in _filings(tables):
        yield Observation(
            entity,
            "edgar.filing",
            day_time(filing["filed"]),
            filing["form"],
            dimension=filing["accession"],
            source_known_at=filing_known_at(filing["filed"], retrieved),
            attributes=_attrs(
                f"sec:{filing['accession']}:{filing['form']}",
                items=",".join(filing["items"]),
                primary_document=filing["document"],
            ),
        )


def _document_facts(payload: RawPayload) -> Iterator[Observation]:
    url, _, fragment = payload.reference.partition("#")
    meta = {k: v[0] for k, v in parse_qs(fragment).items()}
    accession, filed, form = meta.get("accession", ""), meta.get("filed", ""), meta.get("form", "")
    cik = meta.get("cik", "")
    if not (_ACCESSION.match(accession) and _DATE.match(filed) and re.match(r"^[0-9]{10}$", cik)):
        raise ConnectorError("a document reference lacks its filing metadata")
    terms = parse_terms(html_to_text(payload.content))
    known = filing_known_at(filed, payload.retrieved_at)
    cite = f"sec:{accession}:{form}:{url.rsplit('/', 1)[-1]}"
    attrs = _attrs(
        cite,
        confidence=terms.confidence,
        needs_review="true" if terms.needs_review else "false",
        notes=",".join(terms.notes),
    )
    values: dict[str, Any] = {
        "consideration": terms.consideration,
        "cash_per_share": terms.cash_per_share,
        "exchange_ratio": terms.exchange_ratio,
        "spinoff_ratio": terms.spinoff_ratio,
        "acquirer_name": terms.acquirer_name,
        "election": terms.election,
        "mentions_merger": terms.mentions_merger,
        "mentions_bankruptcy": terms.mentions_bankruptcy,
        "mentions_voluntary_delisting": terms.mentions_voluntary_delisting,
        "mentions_spinoff": terms.mentions_spinoff,
    }
    for name, value in values.items():
        if value is None:
            continue
        yield Observation(
            f"sec-cik:{cik}",
            f"edgar.doc.{name}",
            day_time(filed),
            value,
            dimension=accession,
            source_known_at=known,
            attributes=attrs,
        )
