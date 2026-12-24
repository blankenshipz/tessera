"""SEC EDGAR XBRL company-facts connector for the Tessera research connector kit (ADR 0199).

Public US government data; no key. The SEC's fair-access rules are enforced here: a declared
User-Agent with a contact email, and requests spaced at least 0.1 s apart (10 per second)
across every connector in this process that calls a ``sec.gov`` host. A transport error or HTTP
408, 429 or 5xx is retried a few times with backoff; a 403 is not.
Network access goes through an injectable ``httpx.Client`` so tests never touch the network.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, ConfigDict, Field

from tessera_control.connector_kit import (
    VENDOR_RETRY,
    CappedResponse,
    Connector,
    ConnectorError,
    ConnectorLimits,
    FetchContext,
    Observation,
    RawPayload,
    ResponseTooLarge,
    limiter_for,
    send_capped,
    send_with_retry,
)
from tessera_control.dated_rows import MAX_KEY_TEXT, format_utc, parse_utc

__all__ = [
    "SIC_DIVISIONS",
    "UNMAPPED",
    "EdgarCompanyFactsConnector",
    "EdgarSubmissionsConnector",
    "EdgarSubmissionsRequest",
    "SubmissionsReader",
    "acceptance_instant",
    "filing_known_at",
    "normalize_sic",
    "sic_major_group",
    "sic_sector",
    "submissions_sic",
]

DEFAULT_BASE_URL = "https://data.sec.gov"
MIN_INTERVAL_SECONDS = 0.1  # SEC fair access: at most 10 requests per second
DEFAULT_INTERVAL_SECONDS = 0.12
MAX_CIKS_PER_REQUEST = 200
DEFAULT_MAX_BYTES = 128 * 1024 * 1024
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
# Real us-gaap concept names run to at least 167 characters.
MAX_CONCEPT_CHARS = 220
MAX_FIELD_CHARS = MAX_KEY_TEXT
_TAXONOMY = re.compile(r"\A[A-Za-z0-9_.-]{1,128}\Z")
_CONCEPT = re.compile(rf"\A[A-Za-z0-9_.-]{{1,{MAX_CONCEPT_CHARS}}}\Z")
# The dated-row character rule: no control characters ("USD/shares" is a normal unit).
_UNIT = re.compile(r"\A[^\x00-\x1f\x7f]+\Z")
# A period end this long after its filing date is implausible (a mistyped year). Filings do
# name ends slightly ahead, such as the current fiscal year's, so up to a year passes.
MAX_END_AFTER_FILED_DAYS = 366
_FACTS_REFERENCE = re.compile(r"/companyfacts/CIK([0-9]{10})\.json\Z")
NEW_YORK = ZoneInfo("America/New_York")
KNOWN_AT_POLICIES = ("filing_day_end", "acceptance")
DEFAULT_KNOWN_AT_POLICY = "filing_day_end"
DEFAULT_ACCEPTANCE_LAG_SECONDS = 60
MAX_ACCEPTANCE_LAG_SECONDS = 86400
# An acceptance this long before the filing day is implausible (a placeholder or a bad
# cell), so the acceptance policy falls back to the day-end rule for it.
MAX_ACCEPTANCE_LEAD = timedelta(days=5)
# EDGAR writes acceptanceDateTime as "2024-05-02T16:05:12.000Z"; the zone label is not
# reliable (the clock is Eastern), so the suffix is accepted and then ignored.
_ACCEPTANCE = re.compile(
    r"^([0-9]{4}-[0-9]{2}-[0-9]{2})[T ]([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.[0-9]{1,9})?"
    r"(?:Z|[+-]00:?00)?$"
)


def acceptance_instant(text: Any, lag_seconds: float = 0) -> datetime | None:
    """The latest instant an EDGAR ``acceptanceDateTime`` can mean, plus ``lag_seconds``.

    The cell is read both as New York wall-clock time and as UTC and the later reading is
    kept, so a mislabelled zone can never move the result early; an ambiguous New York hour
    (the autumn DST fold) takes its later reading too. ``None`` when the cell is missing or
    does not parse."""
    if not isinstance(text, str):
        return None
    match = _ACCEPTANCE.match(text.strip())
    if match is None:
        return None
    day, hour, minute, second = match.groups()
    try:
        naive = datetime.combine(
            date.fromisoformat(day), dtime(int(hour), int(minute), int(second))
        )
    except ValueError:
        return None
    as_new_york = max(naive.replace(tzinfo=NEW_YORK, fold=fold).astimezone(UTC) for fold in (0, 1))
    as_utc = naive.replace(tzinfo=UTC)
    return max(as_new_york, as_utc) + timedelta(seconds=float(lag_seconds))


def filing_known_at(
    filed: str,
    retrieved_at: str,
    *,
    acceptance: Any = None,
    policy: str = DEFAULT_KNOWN_AT_POLICY,
    acceptance_lag_seconds: float = DEFAULT_ACCEPTANCE_LAG_SECONDS,
) -> str:
    """Conservative ``known_at`` for a filing: by default the next New York midnight in UTC.

    Company facts give only the EDGAR filing date (Eastern time). Some forms accepted as late
    as 10 p.m. ET keep that date, so the end of the New York day bounds every acceptance.
    When the download happened earlier than that bound, the download time is used instead:
    the value was demonstrably known once it was downloaded.

    ``acceptance`` (the submissions ``acceptanceDateTime`` cell, optional) is read by
    ``acceptance_instant`` plus ``acceptance_lag_seconds``:

    - ``policy="filing_day_end"`` (default): the day-end bound, moved later to the
      acceptance when a date adjustment put the acceptance after the filing day.
    - ``policy="acceptance"``: the acceptance, never before the start of the New York
      filing day (a filing accepted after hours is disseminated on its filing date); a
      missing or unparseable acceptance, or one more than five days before the filing day
      (implausible), falls back to the day-end rule.

    Either way the result is capped at the download time. Switching an existing log to
    another policy does not restamp rows already written: a filing whose ``known_at`` becomes
    earlier gets a second release at that time beside the first, and one whose ``known_at``
    becomes later is unchanged. Use a fresh log for the acceptance policy."""
    if policy not in KNOWN_AT_POLICIES:
        raise ConnectorError(f"known_at_policy must be one of {', '.join(KNOWN_AT_POLICIES)}")
    if not _DATE.match(filed or ""):
        raise ConnectorError(f"filing date {filed!r} is not YYYY-MM-DD")
    day = date.fromisoformat(filed)
    day_end = datetime.combine(day + timedelta(days=1), dtime(0, 0), tzinfo=NEW_YORK)
    accepted = (
        None if acceptance is None else acceptance_instant(acceptance, acceptance_lag_seconds)
    )
    if accepted is None:
        bound = day_end.astimezone(UTC)
    elif policy == "acceptance":
        day_start = datetime.combine(day, dtime(0, 0), tzinfo=NEW_YORK).astimezone(UTC)
        if accepted < day_start - MAX_ACCEPTANCE_LEAD:
            bound = max(day_end.astimezone(UTC), accepted)  # implausible: the day-end rule
        else:
            bound = max(accepted, day_start)
    else:
        bound = max(day_end.astimezone(UTC), accepted)
    retrieved = parse_utc(retrieved_at)
    return format_utc(min(bound, retrieved))


class EdgarRequest(BaseModel):
    """The public ingest request: up to 200 CIKs (integers)."""

    model_config = ConfigDict(extra="forbid", strict=True)

    ciks: list[int] = Field(min_length=1, max_length=MAX_CIKS_PER_REQUEST)


class EdgarCompanyFactsConnector(Connector):
    connector_id = "sec.edgar.companyfacts"
    # 2: the company-facts ``frame`` tag is no longer a row attribute (it is later knowledge).
    connector_version = "2"
    licence_label = "us-gov-public"
    known_at_basis = "source"
    request_model = EdgarRequest
    limits = ConnectorLimits(max_runs_per_day=4, max_window_days=36600, cost_cents_per_run=0)

    @classmethod
    def from_operator(cls, settings: Mapping[str, Any], secrets: Mapping[str, str]):
        """The User-Agent contact is operator config (it carries an email), never an agent's."""
        return cls(user_agent=str(settings.get("user_agent", "")))

    def __init__(
        self,
        *,
        user_agent: str,
        base_url: str = DEFAULT_BASE_URL,
        min_interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
        timeout_seconds: float = 30.0,
        max_bytes: int = DEFAULT_MAX_BYTES,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        user_agent = (user_agent or "").strip()
        if not _EMAIL.search(user_agent) or len(user_agent) > 200:
            raise ConnectorError(
                "SEC fair access needs a User-Agent with your name and a contact email, "
                "for example 'Example Research admin@example.com'"
            )
        if min_interval_seconds < MIN_INTERVAL_SECONDS:
            raise ConnectorError("SEC fair access allows at most 10 requests per second")
        if not base_url.startswith("https://"):
            raise ConnectorError("base_url must be https")
        self.user_agent = user_agent
        self.base_url = base_url.rstrip("/")
        self.min_interval_seconds = float(min_interval_seconds)
        self.timeout_seconds = float(timeout_seconds)
        self.max_bytes = int(max_bytes)
        self._client = client
        self._sleep = sleep
        self._monotonic = monotonic
        self._limiter = limiter_for(sleep, monotonic)
        self.vendor_responses = 0

    def public_config(self) -> Mapping[str, Any]:
        # The User-Agent carries a contact email: keep it out of public provenance.
        return {
            "base_url": self.base_url,
            "endpoint": "api/xbrl/companyfacts",
            "min_interval_seconds": self.min_interval_seconds,
        }

    # -- fetch -------------------------------------------------------------------------

    def fetch(self, request: Mapping[str, Any], context: FetchContext) -> Iterable[RawPayload]:
        ciks = request.get("ciks")
        if not isinstance(ciks, list | tuple) or not 1 <= len(ciks) <= MAX_CIKS_PER_REQUEST:
            raise ConnectorError(f"request needs 1-{MAX_CIKS_PER_REQUEST} CIKs")
        client = self._client or httpx.Client(timeout=self.timeout_seconds)
        try:
            for cik in ciks:
                number = _cik(cik)
                url = f"{self.base_url}/api/xbrl/companyfacts/CIK{number:010d}.json"
                response = self._request(client, url)
                if response.status_code == 404:
                    # The SEC has no company-facts file for a CIK that never filed XBRL.
                    context.skip(url, "no_company_facts")
                    continue
                yield RawPayload(
                    reference=url,
                    content=self._content(response, url),
                    retrieved_at=context.now(),
                    media_type="application/json",
                )
        finally:
            if self._client is None:
                client.close()

    def _get(self, client: httpx.Client, url: str) -> bytes:
        return self._content(self._request(client, url), url)

    def _accept(self, url: str) -> str:
        return "application/json"

    def _request(self, client: httpx.Client, url: str) -> CappedResponse:
        try:
            return send_with_retry(
                lambda: self._send(client, url),
                host=_limit_host(url),
                limiter=self._limiter,
                min_interval_seconds=self.min_interval_seconds,
                policy=VENDOR_RETRY,
                on_response=self._count_response,
                sleep=self._sleep,
            )
        except httpx.HTTPError as failure:
            raise ConnectorError(f"EDGAR request failed: {type(failure).__name__}") from None

    def _count_response(self) -> None:
        self.vendor_responses += 1

    def _send(self, client: httpx.Client, url: str) -> CappedResponse:
        headers = {
            "User-Agent": self.user_agent,
            "Accept": self._accept(url),
            "Accept-Encoding": "gzip, deflate",
        }
        return send_capped(
            client,
            "GET",
            url,
            max_bytes=self.max_bytes,
            headers=headers,
            timeout=self.timeout_seconds,
        )

    def _content(self, response: CappedResponse, url: str) -> bytes:
        if response.status_code in (403, 429):
            raise ConnectorError(
                f"EDGAR refused the request ({response.status_code}); check the User-Agent "
                "and slow down (SEC fair access)"
            )
        if response.status_code != 200:
            raise ConnectorError(f"EDGAR returned HTTP {response.status_code} for {url}")
        try:
            return response.content
        except ResponseTooLarge:
            raise ConnectorError(f"EDGAR response is larger than {self.max_bytes} bytes") from None

    # -- normalize ---------------------------------------------------------------------

    def normalize(self, payload: RawPayload) -> Iterable[Observation]:
        match = _FACTS_REFERENCE.search(payload.reference)
        if match is None:
            raise ConnectorError("unexpected EDGAR company facts payload reference")
        try:
            document = json.loads(payload.content)
        except ValueError:
            raise ConnectorError("EDGAR company facts payload is not JSON") from None
        if not isinstance(document, dict) or not isinstance(document.get("facts"), dict):
            raise ConnectorError("EDGAR company facts payload has no facts object")
        if _cik(document.get("cik")) != int(match.group(1)):
            raise ConnectorError("the company facts file is for another CIK")
        entity = f"sec-cik:{match.group(1)}"
        for taxonomy, concepts in sorted(document["facts"].items()):
            if not _TAXONOMY.match(str(taxonomy)) or not isinstance(concepts, dict):
                raise ConnectorError("unexpected taxonomy in EDGAR company facts")
            for concept, body in sorted(concepts.items()):
                units = body.get("units") if isinstance(body, dict) else None
                if not _CONCEPT.match(str(concept)) or not isinstance(units, dict):
                    raise ConnectorError(
                        f"unexpected concept {concept!r} in company facts "
                        f"({len(concept)} characters, at most {MAX_CONCEPT_CHARS} allowed)"
                    )
                for unit, facts in sorted(units.items()):
                    if not _UNIT.match(str(unit)):
                        raise ConnectorError(f"unexpected unit {unit!r} for {concept}")
                    field = f"{taxonomy}/{concept}/{unit}"
                    if len(field) > MAX_FIELD_CHARS:
                        raise ConnectorError(
                            f"the field for {taxonomy}/{concept} is longer than "
                            f"{MAX_FIELD_CHARS} characters with its unit ({len(field)})"
                        )
                    if not isinstance(facts, list):
                        raise ConnectorError(f"facts for {concept}/{unit} are not a list")
                    for fact in facts:
                        yield _observation(entity, field, fact, payload.retrieved_at)


def _observation(entity: str, field: str, fact: Any, retrieved_at: str) -> Observation:
    if not isinstance(fact, dict):
        raise ConnectorError(f"a fact for {field} is not an object")
    end, start, value = fact.get("end"), fact.get("start"), fact.get("val")
    if not _DATE.match(str(end or "")) or (start is not None and not _DATE.match(str(start))):
        raise ConnectorError(f"a fact for {field} has a bad period")
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise ConnectorError(f"a fact for {field} has a non-scalar value")
    # ``frame`` is deliberately not kept: SEC gives a frame to the one fact per period that
    # was filed last, so on an early row it would carry knowledge from a later filing.
    attributes = {
        name: str(fact[name]) for name in ("accn", "form", "fy", "fp") if fact.get(name) is not None
    }
    filed = str(fact.get("filed") or "")
    known_at = filing_known_at(filed, retrieved_at)
    try:
        lead = date.fromisoformat(str(end)) - date.fromisoformat(filed)
    except ValueError:
        raise ConnectorError(f"a fact for {field} has a bad period") from None
    if lead.days > MAX_END_AFTER_FILED_DAYS:
        attributes["end_after_filed_implausible"] = "true"  # kept as filed, and flagged
    return Observation(
        entity=entity,
        field=field,
        event_time=f"{end}T00:00:00Z",
        dimension="" if start is None else f"start={start}",
        value=value,
        source_known_at=known_at,
        attributes=tuple(sorted(attributes.items())),
    )


def _limit_host(url: str) -> str:
    """The SEC limits a caller across all its hosts, so data.sec.gov and www.sec.gov share."""
    host = (urlsplit(url).hostname or "").lower()
    return "sec.gov" if host == "sec.gov" or host.endswith(".sec.gov") else host


def _cik(value: Any) -> int:
    try:
        number = int(str(value).strip().removeprefix("CIK"))
    except (TypeError, ValueError):
        raise ConnectorError(f"{value!r} is not a CIK") from None
    if not 0 < number < 10**10:
        raise ConnectorError(f"{value!r} is not a CIK")
    return number


# Public submissions (filing list) reader; imported last because it builds on the above.
from .filings import (  # noqa: E402
    EdgarSubmissionsConnector,
    EdgarSubmissionsRequest,
    SubmissionsReader,
    submissions_sic,
)
from .sic import (  # noqa: E402
    SIC_DIVISIONS,
    UNMAPPED,
    normalize_sic,
    sic_major_group,
    sic_sector,
)
