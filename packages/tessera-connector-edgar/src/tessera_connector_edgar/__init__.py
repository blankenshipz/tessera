"""SEC EDGAR XBRL company-facts connector for the Tessera research connector kit (ADR 0199).

Public US government data; no key. The SEC's fair-access rules are enforced here: a declared
User-Agent with a contact email, and requests spaced at least 0.1 s apart (10 per second).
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
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, ConfigDict, Field

from tessera_control.connector_kit import (
    Connector,
    ConnectorError,
    ConnectorLimits,
    FetchContext,
    Observation,
    RawPayload,
)
from tessera_control.dated_rows import format_utc, parse_utc

__all__ = [
    "EdgarCompanyFactsConnector",
    "EdgarSubmissionsConnector",
    "EdgarSubmissionsRequest",
    "SubmissionsReader",
    "filing_known_at",
]

DEFAULT_BASE_URL = "https://data.sec.gov"
MIN_INTERVAL_SECONDS = 0.1  # SEC fair access: at most 10 requests per second
DEFAULT_INTERVAL_SECONDS = 0.12
MAX_CIKS_PER_REQUEST = 200
DEFAULT_MAX_BYTES = 128 * 1024 * 1024
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
NEW_YORK = ZoneInfo("America/New_York")


def filing_known_at(filed: str, retrieved_at: str) -> str:
    """Conservative ``known_at`` for a filing date: the next New York midnight in UTC.

    Company facts give only the EDGAR filing date (Eastern time). Some forms accepted as late
    as 10 p.m. ET keep that date, so the end of the New York day bounds every acceptance.
    When the download happened earlier than that bound, the download time is used instead:
    the value was demonstrably known once it was downloaded."""
    if not _DATE.match(filed or ""):
        raise ConnectorError(f"filing date {filed!r} is not YYYY-MM-DD")
    day = date.fromisoformat(filed)
    bound = datetime.combine(day + timedelta(days=1), dtime(0, 0), tzinfo=NEW_YORK)
    retrieved = parse_utc(retrieved_at)
    return format_utc(min(bound.astimezone(UTC), retrieved))


class EdgarRequest(BaseModel):
    """The public ingest request: up to 200 CIKs (integers)."""

    model_config = ConfigDict(extra="forbid", strict=True)

    ciks: list[int] = Field(min_length=1, max_length=MAX_CIKS_PER_REQUEST)


class EdgarCompanyFactsConnector(Connector):
    connector_id = "sec.edgar.companyfacts"
    connector_version = "1"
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
        self._last_request: float | None = None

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
                content = self._get(client, url)
                yield RawPayload(
                    reference=url,
                    content=content,
                    retrieved_at=context.now(),
                    media_type="application/json",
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
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/json",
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
        content = response.content
        if len(content) > self.max_bytes:
            raise ConnectorError(f"EDGAR response is larger than {self.max_bytes} bytes")
        return content

    # -- normalize ---------------------------------------------------------------------

    def normalize(self, payload: RawPayload) -> Iterable[Observation]:
        try:
            document = json.loads(payload.content)
        except ValueError:
            raise ConnectorError("EDGAR company facts payload is not JSON") from None
        if not isinstance(document, dict) or not isinstance(document.get("facts"), dict):
            raise ConnectorError("EDGAR company facts payload has no facts object")
        entity = f"sec-cik:{_cik(document.get('cik')):010d}"
        for taxonomy, concepts in sorted(document["facts"].items()):
            if not _NAME.match(str(taxonomy)) or not isinstance(concepts, dict):
                raise ConnectorError("unexpected taxonomy in EDGAR company facts")
            for concept, body in sorted(concepts.items()):
                units = body.get("units") if isinstance(body, dict) else None
                if not _NAME.match(str(concept)) or not isinstance(units, dict):
                    raise ConnectorError(f"unexpected concept {concept!r} in company facts")
                for unit, facts in sorted(units.items()):
                    if not isinstance(facts, list):
                        raise ConnectorError(f"facts for {concept}/{unit} are not a list")
                    for fact in facts:
                        yield _observation(
                            entity, f"{taxonomy}/{concept}/{unit}", fact, payload.retrieved_at
                        )


def _observation(entity: str, field: str, fact: Any, retrieved_at: str) -> Observation:
    if not isinstance(fact, dict):
        raise ConnectorError(f"a fact for {field} is not an object")
    end, start, value = fact.get("end"), fact.get("start"), fact.get("val")
    if not _DATE.match(str(end or "")) or (start is not None and not _DATE.match(str(start))):
        raise ConnectorError(f"a fact for {field} has a bad period")
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise ConnectorError(f"a fact for {field} has a non-scalar value")
    attributes = tuple(
        sorted(
            (name, str(fact[name]))
            for name in ("accn", "form", "fy", "fp", "frame")
            if fact.get(name) is not None
        )
    )
    return Observation(
        entity=entity,
        field=field,
        event_time=f"{end}T00:00:00Z",
        dimension="" if start is None else f"start={start}",
        value=value,
        source_known_at=filing_known_at(str(fact.get("filed") or ""), retrieved_at),
        attributes=attributes,
    )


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
)
