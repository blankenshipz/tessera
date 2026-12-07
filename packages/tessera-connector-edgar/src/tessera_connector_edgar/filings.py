"""EDGAR submissions (filing lists) for the Tessera research connector kit. Public data, no key.

Generic helpers for ``https://data.sec.gov/submissions/CIK##########.json`` and its older
pages, plus ``EdgarSubmissionsConnector``: one ``edgar.filing`` row per filing, every form
(or a requested form list) and every 8-K item kept. It fetches no filing documents and
parses no deal terms.

A filing's ``known_at`` is ``filing_known_at``: the next New York midnight after the filing
date (or the download time when earlier), never the acceptance timestamp, whose zone EDGAR
does not state reliably.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any
from urllib.parse import parse_qs, urlencode

import httpx
from pydantic import BaseModel, ConfigDict, Field

from tessera_control.connector_kit import (
    ConnectorError,
    ConnectorLimits,
    FetchContext,
    Observation,
    RawPayload,
)

from . import MAX_CIKS_PER_REQUEST, EdgarCompanyFactsConnector, _cik, filing_known_at

__all__ = [
    "ACCESSION_PATTERN",
    "DATE_PATTERN",
    "DOCUMENT_PATTERN",
    "MAX_PAGES_PER_CIK",
    "PAGE_PATTERN",
    "EdgarSubmissionsConnector",
    "EdgarSubmissionsRequest",
    "SubmissionsReader",
    "filing_items",
    "iter_filings",
    "load_json",
    "parse_cik",
]

MAX_PAGES_PER_CIK = 20
MAX_FORMS = 100
ACCESSION_PATTERN = re.compile(r"^[0-9]{10}-[0-9]{2}-[0-9]{6}$")
PAGE_PATTERN = re.compile(r"^CIK[0-9]{10}-submissions-[0-9]{3}\.json$")
DOCUMENT_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.(htm|html|txt)$")
DATE_PATTERN = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_FORM = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ./-]{0,31}$")  # no comma: the list separator

parse_cik = _cik


def filing_items(text: Any) -> tuple[str, ...]:
    """The sorted, de-duplicated item numbers of an ``items`` cell ("2.01,9.01")."""
    if not isinstance(text, str) or not text:
        return ()
    return tuple(sorted({part.strip() for part in text.split(",") if part.strip()}))


def load_json(content: bytes, where: str) -> dict[str, Any]:
    try:
        document = json.loads(content)
    except ValueError:
        raise ConnectorError(f"{where}: not JSON") from None
    if not isinstance(document, dict):
        raise ConnectorError(f"{where}: not a JSON object")
    return document


def iter_filings(
    tables: Iterable[Mapping[str, Any]],
    *,
    keep: Callable[[str, tuple[str, ...]], bool] | None = None,
) -> Iterator[dict[str, Any]]:
    """Rows of the column-oriented filings tables; ``keep(form, items)`` filters them.

    A row ``keep`` drops is not validated further; a kept row with a bad accession or
    filing date halts the read."""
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
            items = filing_items((table.get("items") or [""] * size)[i])
            if keep is not None and not keep(form, items):
                continue
            accession, filed = str(table["accessionNumber"][i]), str(table["filingDate"][i])
            if not ACCESSION_PATTERN.match(accession) or not DATE_PATTERN.match(filed):
                raise ConnectorError("a submissions filing has a bad accession or date")
            document = str((table.get("primaryDocument") or [""] * size)[i] or "")
            yield {
                "accession": accession,
                "document": document if DOCUMENT_PATTERN.match(document) else "",
                "filed": filed,
                "form": form,
                "items": items,
            }


class SubmissionsReader:
    """The paged submissions fetch for one CIK through a caller's throttled ``get``.

    ``pages`` yields ``(url, content, table)`` for the main file and then, when asked, at
    most ``MAX_PAGES_PER_CIK`` older pages; ``table`` is the filings table of that page."""

    def __init__(self, base_url: str, get: Callable[[str], bytes]):
        self.base_url = base_url.rstrip("/")
        self._get = get

    def pages(
        self, cik: Any, *, include_older_pages: bool = True
    ) -> Iterator[tuple[str, bytes, Mapping[str, Any]]]:
        number = parse_cik(cik)
        url = f"{self.base_url}/submissions/CIK{number:010d}.json"
        content = self._get(url)
        document = load_json(content, url)
        filings = document.get("filings", {})
        if not isinstance(filings, dict):
            raise ConnectorError(f"{url}: filings is not an object")
        yield url, content, filings.get("recent", {}) or {}
        if not include_older_pages:
            return
        for page in (filings.get("files") or [])[:MAX_PAGES_PER_CIK]:
            name = page.get("name") if isinstance(page, dict) else None
            if not isinstance(name, str) or not PAGE_PATTERN.match(name):
                raise ConnectorError("unexpected submissions page name")
            page_url = f"{self.base_url}/submissions/{name}"
            page_content = self._get(page_url)
            yield page_url, page_content, load_json(page_content, page_url)


class EdgarSubmissionsRequest(BaseModel):
    """Up to 200 CIKs; ``forms`` (exact EDGAR form names) narrows the rows, else all forms."""

    model_config = ConfigDict(extra="forbid", strict=True)

    ciks: list[int] = Field(min_length=1, max_length=MAX_CIKS_PER_REQUEST)
    forms: list[str] | None = Field(default=None, min_length=1, max_length=MAX_FORMS)
    include_older_pages: bool = True


class EdgarSubmissionsConnector(EdgarCompanyFactsConnector):
    """Public EDGAR filing lists: one ``edgar.filing`` row per filing, every 8-K item kept."""

    connector_id = "edgar.submissions"
    connector_version = "1"
    licence_label = "us-gov-public"
    known_at_basis = "source"
    request_model = EdgarSubmissionsRequest
    limits = ConnectorLimits(max_runs_per_day=4, max_window_days=36600, cost_cents_per_run=0)

    def public_config(self) -> Mapping[str, Any]:
        # The User-Agent carries a contact email: keep it out of public provenance.
        return {
            "base_url": self.base_url,
            "endpoint": "submissions",
            "min_interval_seconds": self.min_interval_seconds,
        }

    def fetch(self, request: Mapping[str, Any], context: FetchContext) -> Iterable[RawPayload]:
        try:
            parsed = EdgarSubmissionsRequest.model_validate(
                {k: v for k, v in request.items() if k != "window"}
            )
        except ValueError:
            raise ConnectorError("the EDGAR submissions request is invalid") from None
        for form in parsed.forms or ():
            if not _FORM.match(form):
                raise ConnectorError(f"{form!r} is not an EDGAR form name")
        client = self._client or httpx.Client(timeout=self.timeout_seconds)
        try:
            # The form filter travels with each payload so normalize (and a replay from
            # custody) applies the same filter.
            fragment = (
                ""
                if parsed.forms is None
                else "#" + urlencode({"forms": ",".join(sorted(set(parsed.forms)))})
            )
            reader = SubmissionsReader(self.base_url, lambda url: self._get(client, url))
            for cik in dict.fromkeys(parsed.ciks):
                pages = reader.pages(cik, include_older_pages=parsed.include_older_pages)
                for url, content, _ in pages:
                    yield RawPayload(url + fragment, content, context.now(), "application/json")
        finally:
            if self._client is None:
                client.close()

    def normalize(self, payload: RawPayload) -> Iterable[Observation]:
        reference, _, fragment = payload.reference.partition("#")
        name = reference.rsplit("/", 1)[-1]
        match = re.match(r"^CIK([0-9]{10})", name)
        if "/submissions/" not in reference or match is None:
            raise ConnectorError("unexpected EDGAR submissions payload reference")
        cik = match.group(1)
        document = load_json(payload.content, reference)
        if "filings" in document:  # the main file: its recent table
            if parse_cik(document.get("cik")) != int(cik):
                raise ConnectorError("the submissions file is for another CIK")
            filings = document["filings"]
            table = filings.get("recent", {}) if isinstance(filings, dict) else None
            if not isinstance(table, dict):
                raise ConnectorError("the submissions file has no recent filings table")
        else:
            table = document
        listed = parse_qs(fragment).get("forms")
        forms = None if not listed else frozenset(listed[0].split(","))
        keep = None if forms is None else (lambda form, _items: form in forms)
        for filing in iter_filings([table], keep=keep):
            attributes = {
                "cite": f"sec:{filing['accession']}:{filing['form']}",
                "items": ",".join(filing["items"]),
                "primary_document": filing["document"],
                "source": "sec.edgar",
            }
            yield Observation(
                f"sec-cik:{cik}",
                "edgar.filing",
                f"{filing['filed']}T00:00:00Z",
                filing["form"],
                dimension=filing["accession"],
                source_known_at=filing_known_at(filing["filed"], payload.retrieved_at),
                attributes=tuple(sorted((k, v[:256]) for k, v in attributes.items() if v)),
            )
