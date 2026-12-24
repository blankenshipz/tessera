"""EDGAR submissions (filing lists) for the Tessera research connector kit. Public data, no key.

Generic helpers for ``https://data.sec.gov/submissions/CIK##########.json`` and its older
pages, plus ``EdgarSubmissionsConnector``: one ``edgar.filing`` row per filing, every form
(or a requested form list) and every 8-K item kept. It fetches no filing documents and
parses no deal terms.

A filing's ``known_at`` is ``filing_known_at``. By default (``known_at_policy =
"filing_day_end"``) it is the next New York midnight after the filing date, moved later only
when the acceptance timestamp falls after that day; the download time caps it. With
``known_at_policy = "acceptance"`` it is the acceptance timestamp read as the later of New
York wall-clock time and UTC (EDGAR does not state its zone reliably) plus
``acceptance_lag_seconds``. ``acceptanceDateTime`` and ``reportDate`` are kept as row
attributes either way. The policy applies to rows as they are first written: switching an
existing log to another policy does not restamp them, so start a fresh log for it.

Older submission pages are never dropped silently: a CIK that lists more older pages than
``max_older_pages`` halts the read, and the main file's payload records how many older pages
were listed and read (an ``edgar.filing_pages`` row known at download).

The main file also states the filer's SIC code (connector version 4). It becomes one
``edgar.filer_sic`` row per filer and download day: the value is the four-digit code, or "" when
the file has none or an invalid one (``sic_dropped`` marks the latter), and ``sic_description``
is an attribute. The file gives only the *current* code, with no history, so the row is known at
download and never earlier. Older pages carry no SIC and give no such row.

Nothing is shortened or dropped silently either. A primary document name that cannot be a path
in an Archives URL is replaced by its sha256 (``primary_document_sha256``) and
``primary_document_dropped``; any attribute cut to a length limit has ``<name>_truncated``.
"""

from __future__ import annotations

import hashlib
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
from tessera_control.dated_rows import MAX_ATTRIBUTE_TEXT

from . import (
    DEFAULT_ACCEPTANCE_LAG_SECONDS,
    DEFAULT_KNOWN_AT_POLICY,
    KNOWN_AT_POLICIES,
    MAX_ACCEPTANCE_LAG_SECONDS,
    MAX_CIKS_PER_REQUEST,
    EdgarCompanyFactsConnector,
    _cik,
    filing_known_at,
)
from .sic import normalize_sic

__all__ = [
    "ACCESSION_PATTERN",
    "DATE_PATTERN",
    "DOCUMENT_PATTERN",
    "MAX_OLDER_PAGES_LIMIT",
    "MAX_PAGES_PER_CIK",
    "PAGE_PATTERN",
    "EdgarSubmissionsConnector",
    "EdgarSubmissionsRequest",
    "SubmissionsReader",
    "filing_items",
    "iter_filings",
    "load_json",
    "parse_cik",
    "submissions_sic",
]

MAX_PAGES_PER_CIK = 20  # default number of older submission pages read per CIK
MAX_OLDER_PAGES_LIMIT = 200  # the most a request may ask for
MAX_FORMS = 100
ACCESSION_PATTERN = re.compile(r"^[0-9]{10}-[0-9]{2}-[0-9]{6}$")
PAGE_PATTERN = re.compile(r"^CIK[0-9]{10}-submissions-[0-9]{3}\.json$")
# A relative path of at most 256 characters and any extension ("xslF345X05/primary_doc.xml"):
# this name goes into an Archives URL, so no segment may be empty, "." or "..". ``\Z``, not
# ``$``, which would accept a trailing newline.
DOCUMENT_PATTERN = re.compile(r"^(?!(?:.*/)?\.{0,2}(?:/|\Z))[A-Za-z0-9][A-Za-z0-9._/-]{0,255}\Z")
# The narrower names a reader that downloads the document as a web page can use: one segment.
WEB_DOCUMENT_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,249}\.(htm|html|txt)\Z")
MAX_CELL_CHARS = 64  # an optional date or timestamp cell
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


def submissions_sic(document: Mapping[str, Any]) -> tuple[str, str]:
    """The filer's ``(sic, sic_description)`` from a main submissions document.

    ``sic`` is four digits, or "" when absent, empty, null or not a code. The description is the
    text as written, stripped and cut to the attribute limit, or "". Never raises on either."""
    return normalize_sic(document.get("sic")), _sic_description(document)[:MAX_ATTRIBUTE_TEXT]


def _sic_description(document: Mapping[str, Any]) -> str:
    text = document.get("sicDescription")
    return text.strip() if isinstance(text, str) else ""


def iter_filings(
    tables: Iterable[Mapping[str, Any]],
    *,
    keep: Callable[[str, tuple[str, ...]], bool] | None = None,
) -> Iterator[dict[str, Any]]:
    """Rows of the column-oriented filings tables; ``keep(form, items)`` filters them.

    A row ``keep`` drops is not validated further; a kept row with a bad accession or
    filing date halts the read. ``primary_document`` is "" when there is none or its name does
    not match ``DOCUMENT_PATTERN``; ``document_sha256`` then tells the two apart. ``document``
    is the same name for a reader that fetches it as a web page: "" for any name that is not a
    single ``.htm``, ``.html`` or ``.txt`` segment. ``truncated`` names the optional cells that
    were cut."""
    for table in tables:
        if not table:
            continue
        columns = ("accessionNumber", "filingDate", "form")
        if not all(isinstance(table.get(c), list) for c in columns):
            raise ConnectorError("a submissions filings table lacks its columns")
        size = len(table["accessionNumber"])
        optional = ("items", "primaryDocument", "acceptanceDateTime", "reportDate")
        for column in (*columns, *optional):
            cells = table.get(column)
            if cells is not None and (not isinstance(cells, list) or len(cells) != size):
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
            kept = DOCUMENT_PATTERN.match(document) is not None
            acceptance, acceptance_cut = _cell(table, "acceptanceDateTime", i, size)
            report_date, report_date_cut = _cell(table, "reportDate", i, size)
            cut = (("acceptance", acceptance_cut), ("report_date", report_date_cut))
            yield {
                "acceptance": acceptance,
                "accession": accession,
                "document": document if WEB_DOCUMENT_PATTERN.match(document) else "",
                "document_sha256": _sha256(document) if document and not kept else "",
                "filed": filed,
                "form": form,
                "items": items,
                "primary_document": document if kept else "",
                "report_date": report_date,
                "truncated": tuple(name for name, was_cut in cut if was_cut),
            }


def _cell(table: Mapping[str, Any], column: str, i: int, size: int) -> tuple[str, bool]:
    """An optional text cell as written ("" when absent or not text), and whether it was cut."""
    value = (table.get(column) or [""] * size)[i]
    text = value.strip() if isinstance(value, str) else ""
    return text[:MAX_CELL_CHARS], len(text) > MAX_CELL_CHARS


def _sha256(text: str) -> str:
    # JSON can carry a lone surrogate, which plain UTF-8 refuses.
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _attributes(values: Mapping[str, str]) -> tuple[tuple[str, str], ...]:
    """Row attributes without the empty ones; one cut to the limit has ``<name>_truncated``."""
    out = {}
    for name, text in values.items():
        if text:
            out[name] = text[:MAX_ATTRIBUTE_TEXT]
        if len(text) > MAX_ATTRIBUTE_TEXT:
            out[f"{name}_truncated"] = "true"
    return tuple(sorted(out.items()))


class SubmissionsReader:
    """The paged submissions fetch for one CIK through a caller's throttled ``get``.

    ``pages`` yields ``(url, content, table)`` for the main file and then, when asked, the
    older pages; ``table`` is the filings table of that page. A CIK listing more than
    ``max_older_pages`` older pages halts with ``ConnectorError`` before any older page is
    read, unless the caller passes ``truncate=True`` and records the shortfall itself (the
    security master does, through ``pages_expected``). ``older_pages_listed`` and
    ``older_pages_read`` describe the last CIK read."""

    def __init__(self, base_url: str, get: Callable[[str], bytes]):
        self.base_url = base_url.rstrip("/")
        self._get = get
        self.older_pages_listed = 0
        self.older_pages_read = 0

    def pages(
        self,
        cik: Any,
        *,
        include_older_pages: bool = True,
        max_older_pages: int = MAX_PAGES_PER_CIK,
        truncate: bool = False,
    ) -> Iterator[tuple[str, bytes, Mapping[str, Any]]]:
        if isinstance(max_older_pages, bool) or not 0 <= max_older_pages <= MAX_OLDER_PAGES_LIMIT:
            raise ConnectorError(f"max_older_pages must be 0-{MAX_OLDER_PAGES_LIMIT}")
        number = parse_cik(cik)
        url = f"{self.base_url}/submissions/CIK{number:010d}.json"
        content = self._get(url)
        document = load_json(content, url)
        filings = document.get("filings", {})
        if not isinstance(filings, dict):
            raise ConnectorError(f"{url}: filings is not an object")
        files = filings.get("files") or []
        if not isinstance(files, list):
            raise ConnectorError(f"{url}: files is not a list")
        self.older_pages_listed = len(files)
        self.older_pages_read = 0
        if include_older_pages and len(files) > max_older_pages and not truncate:
            raise ConnectorError(
                f"CIK {number:010d} lists {len(files)} older submissions pages; more than "
                f"max_older_pages ({max_older_pages}). Raise max_older_pages (at most "
                f"{MAX_OLDER_PAGES_LIMIT}) or set include_older_pages=false"
            )
        yield url, content, filings.get("recent", {}) or {}
        if not include_older_pages:
            return
        for page in files[:max_older_pages]:
            name = page.get("name") if isinstance(page, dict) else None
            if not isinstance(name, str) or not PAGE_PATTERN.match(name):
                raise ConnectorError("unexpected submissions page name")
            page_url = f"{self.base_url}/submissions/{name}"
            page_content = self._get(page_url)
            self.older_pages_read += 1
            yield page_url, page_content, load_json(page_content, page_url)


class EdgarSubmissionsRequest(BaseModel):
    """Up to 200 CIKs; ``forms`` (exact EDGAR form names) narrows the rows, else all forms.

    ``max_older_pages`` bounds the older submissions pages read per CIK; a CIK listing more
    halts the run rather than losing history silently."""

    model_config = ConfigDict(extra="forbid", strict=True)

    ciks: list[int] = Field(min_length=1, max_length=MAX_CIKS_PER_REQUEST)
    forms: list[str] | None = Field(default=None, min_length=1, max_length=MAX_FORMS)
    include_older_pages: bool = True
    max_older_pages: int = Field(default=MAX_PAGES_PER_CIK, ge=0, le=MAX_OLDER_PAGES_LIMIT)


class EdgarSubmissionsConnector(EdgarCompanyFactsConnector):
    """Public EDGAR filing lists: one ``edgar.filing`` row per filing, every 8-K item kept."""

    connector_id = "edgar.submissions"
    # 2: acceptance/report-date attributes, ``known_at_policy``, ``edgar.filing_pages`` rows,
    # and a halt (never a silent cut) when a CIK lists more older pages than requested.
    # 3: every primary document name is kept (any extension, with its path) or marked dropped,
    # and every shortened attribute is marked.
    # 4: an ``edgar.filer_sic`` row per filer with its current SIC code, known at download.
    connector_version = "4"
    licence_label = "us-gov-public"
    known_at_basis = "source"
    request_model = EdgarSubmissionsRequest
    limits = ConnectorLimits(max_runs_per_day=4, max_window_days=36600, cost_cents_per_run=0)

    @classmethod
    def from_operator(cls, settings: Mapping[str, Any], secrets: Mapping[str, str]):
        options: dict[str, Any] = {"user_agent": str(settings.get("user_agent", ""))}
        if "known_at_policy" in settings:
            options["known_at_policy"] = settings["known_at_policy"]
        if "acceptance_lag_seconds" in settings:
            options["acceptance_lag_seconds"] = settings["acceptance_lag_seconds"]
        return cls(**options)

    def __init__(
        self,
        *,
        known_at_policy: str = DEFAULT_KNOWN_AT_POLICY,
        acceptance_lag_seconds: float = DEFAULT_ACCEPTANCE_LAG_SECONDS,
        **options: Any,
    ):
        super().__init__(**options)
        if known_at_policy not in KNOWN_AT_POLICIES:
            raise ConnectorError(f"known_at_policy must be one of {', '.join(KNOWN_AT_POLICIES)}")
        if (
            isinstance(acceptance_lag_seconds, bool)
            or not isinstance(acceptance_lag_seconds, int | float)
            or not 0 <= acceptance_lag_seconds <= MAX_ACCEPTANCE_LAG_SECONDS
        ):
            raise ConnectorError(
                f"acceptance_lag_seconds must be 0-{MAX_ACCEPTANCE_LAG_SECONDS} seconds"
            )
        self.known_at_policy = known_at_policy
        self.acceptance_lag_seconds = float(acceptance_lag_seconds)

    def public_config(self) -> Mapping[str, Any]:
        # The User-Agent carries a contact email: keep it out of public provenance.
        return {
            "acceptance_lag_seconds": self.acceptance_lag_seconds,
            "base_url": self.base_url,
            "endpoint": "submissions",
            "known_at_policy": self.known_at_policy,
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
                pages = reader.pages(
                    cik,
                    include_older_pages=parsed.include_older_pages,
                    max_older_pages=parsed.max_older_pages,
                )
                for index, (url, content, _) in enumerate(pages):
                    reference = url + fragment
                    if index == 0:
                        # The main file records how many older pages this run reads; the
                        # reader has already halted when it would read fewer than listed.
                        read = reader.older_pages_listed if parsed.include_older_pages else 0
                        extra = urlencode({"older_pages_read": read})
                        reference += ("&" if fragment else "#") + extra
                    yield RawPayload(reference, content, context.now(), "application/json")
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
        query = parse_qs(fragment)
        if "filings" in document:  # the main file: its recent table
            if parse_cik(document.get("cik")) != int(cik):
                raise ConnectorError("the submissions file is for another CIK")
            filings = document["filings"]
            table = filings.get("recent", {}) if isinstance(filings, dict) else None
            if not isinstance(table, dict):
                raise ConnectorError("the submissions file has no recent filings table")
            files = filings.get("files") or []
            read = query.get("older_pages_read")
            if read:  # absent on payloads stored by connector version 1
                if not isinstance(files, list) or not read[0].isdigit():
                    raise ConnectorError("the submissions page count is malformed")
                if int(read[0]) > len(files):
                    raise ConnectorError("the submissions page count exceeds the listed pages")
                yield Observation(
                    f"sec-cik:{cik}",
                    "edgar.filing_pages",
                    f"{payload.retrieved_at[:10]}T00:00:00Z",
                    json.dumps(
                        {"expected": len(files), "read": int(read[0])},
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                    source_known_at=payload.retrieved_at,
                    attributes=(("source", "sec.edgar"),),
                )
            yield _sic_observation(cik, document, payload.retrieved_at)
        else:
            table = document
        listed = query.get("forms")
        forms = None if not listed else frozenset(listed[0].split(","))
        keep = None if forms is None else (lambda form, _items: form in forms)
        for filing in iter_filings([table], keep=keep):
            attributes = {
                "acceptance_datetime": filing["acceptance"],
                "cite": f"sec:{filing['accession']}:{filing['form']}",
                "items": ",".join(filing["items"]),
                "primary_document": filing["primary_document"],
                "report_date": filing["report_date"],
                "source": "sec.edgar",
            }
            if filing["document_sha256"]:
                attributes["primary_document_dropped"] = "true"
                attributes["primary_document_sha256"] = filing["document_sha256"]
            for cell in filing["truncated"]:
                name = "acceptance_datetime" if cell == "acceptance" else cell
                attributes[f"{name}_truncated"] = "true"
            yield Observation(
                f"sec-cik:{cik}",
                "edgar.filing",
                f"{filing['filed']}T00:00:00Z",
                filing["form"],
                dimension=filing["accession"],
                source_known_at=filing_known_at(
                    filing["filed"],
                    payload.retrieved_at,
                    acceptance=filing["acceptance"] or None,
                    policy=self.known_at_policy,
                    acceptance_lag_seconds=self.acceptance_lag_seconds,
                ),
                attributes=_attributes(attributes),
            )


def _sic_observation(cik: str, document: Mapping[str, Any], retrieved_at: str) -> Observation:
    """The filer's current SIC, dated the download day like ``edgar.filing_pages``."""
    sic, _ = submissions_sic(document)
    attributes = {"sic_description": _sic_description(document), "source": "sec.edgar"}
    if not sic and document.get("sic") not in (None, ""):
        attributes["sic_dropped"] = "true"
    return Observation(
        f"sec-cik:{cik}",
        "edgar.filer_sic",
        f"{retrieved_at[:10]}T00:00:00Z",
        sic,
        source_known_at=retrieved_at,
        attributes=_attributes(attributes),
    )
