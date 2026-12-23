"""Tiingo end-of-day prices connector (``GET /tiingo/daily/<ticker>/prices``).

Each daily bar becomes dated rows ``(tiingo:<TICKER>, <field>, <date>, 1d)``. Raw prices and
corporate actions are known at exactly a conservative New York time after the session (06:00
the next day by default), whatever the download time, so a later vendor revision is always a
re-stamped revision in place. A bar downloaded before that time is not stored (an overlapping
later run stores it). Adjusted values are rewritten by every later action, so they are known
only at download.

A bar that fails its checks halts the ingest. With the operator policy
``bad_rows="skip_and_flag"`` it is left out instead, with one ``tiingo.eod.rejected`` marker row
known at download; the other bars and tickers are stored.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any, ClassVar, Literal
from urllib.parse import parse_qs, quote, unquote, urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field

from tessera_control.connector_kit import (
    BAD_ROWS,
    BadRows,
    Connector,
    ConnectorError,
    ConnectorLimits,
    FetchContext,
    Observation,
    RawPayload,
    rejected_row,
    row_digest,
)
from tessera_control.dated_rows import MAX_VALUE_TEXT

from ._http import (
    DEFAULT_LICENCE_LABEL,
    TiingoHttp,
    TiingoHttpConfig,
    check_choice,
    licence_label_of,
    operator_options,
)
from ._time import EOD_AVAILABILITY, eod_known_at, ingest_window
from .news import Ticker

__all__ = ["REJECTED_BAR", "EodPolicy", "TiingoEodConnector", "TiingoEodRequest"]

REJECTED_BAR = "tiingo.eod.rejected"  # the field of a marker row

GROUPS = ("raw", "actions", "adjusted")
GROUP_FIELDS: dict[str, tuple[tuple[str, str], ...]] = {
    "raw": (
        ("open", "open"),
        ("high", "high"),
        ("low", "low"),
        ("close", "close"),
        ("volume", "volume"),
    ),
    "actions": (("divCash", "div_cash"), ("splitFactor", "split_factor")),
    "adjusted": (
        ("adjOpen", "adj_open"),
        ("adjHigh", "adj_high"),
        ("adjLow", "adj_low"),
        ("adjClose", "adj_close"),
        ("adjVolume", "adj_volume"),
    ),
}
META_FIELDS = (
    ("name", "meta.name"),
    ("exchangeCode", "meta.exchange_code"),
    ("startDate", "meta.start_date"),
    ("endDate", "meta.end_date"),
)
_BAR_DATE = re.compile(
    r"^([0-9]{4}-[0-9]{2}-[0-9]{2})(?:T([0-9]{2}:[0-9]{2}:[0-9]{2})(\.[0-9]{1,6})?(Z|\+00:00)?)?$"
)
_PATH = re.compile(r"/tiingo/daily/([^/?#]+)(/prices)?$")
_SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9\-]{0,31}$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class TiingoEodRequest(BaseModel):
    """The public ingest request. Bar dates come from the ingest window."""

    model_config = ConfigDict(extra="forbid", strict=True)

    tickers: list[Ticker] = Field(min_length=1, max_length=100)
    groups: list[Literal["raw", "actions", "adjusted"]] = Field(
        default_factory=lambda: ["raw", "actions"], min_length=1, max_length=3
    )
    include_meta: bool = False


@dataclass(frozen=True)
class EodPolicy:
    eod_availability: Literal["next_day_0600_et", "same_day_2000_et", "same_day_1730_et"] = (
        "next_day_0600_et"
    )
    unfinished_bars: Literal["drop", "refuse"] = "drop"
    bad_rows: BadRows = "halt"

    def __post_init__(self) -> None:
        check_choice("eod_availability", self.eod_availability, EOD_AVAILABILITY)
        check_choice("unfinished_bars", self.unfinished_bars, ("drop", "refuse"))
        check_choice("bad_rows", self.bad_rows, BAD_ROWS)


class TiingoEodConnector(Connector):
    connector_id = "tiingo.eod"
    connector_version = "1"
    licence_label = DEFAULT_LICENCE_LABEL
    known_at_basis = "source"
    request_model = TiingoEodRequest
    secret_names: ClassVar[tuple[str, ...]] = ("api_key",)
    limits = ConnectorLimits(max_runs_per_day=4, max_window_days=36600, cost_cents_per_run=0)

    @classmethod
    def from_operator(cls, settings: Mapping[str, Any], secrets: Mapping[str, str]):
        http, policy, label = operator_options(settings, EodPolicy)
        return cls(
            api_key=secrets.get("api_key", ""), http=http, policy=policy, licence_label=label
        )

    def __init__(
        self,
        *,
        api_key: str,
        http: TiingoHttpConfig | None = None,
        policy: EodPolicy | None = None,
        licence_label: str = DEFAULT_LICENCE_LABEL,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self._http = TiingoHttp(
            api_key=api_key, config=http, client=client, sleep=sleep, monotonic=monotonic
        )
        self.policy = policy if policy is not None else EodPolicy()
        if not isinstance(self.policy, EodPolicy):
            raise ConnectorError("the Tiingo EOD policy is invalid")
        self.licence_label = licence_label_of({"licence_label": licence_label})

    def __repr__(self) -> str:  # never show the token
        return f"TiingoEodConnector(base_url={self._http.config.base_url!r})"

    @property
    def vendor_responses(self) -> int:
        return self._http.responses

    def public_config(self) -> Mapping[str, Any]:
        return {
            "endpoint": "tiingo/daily",
            **self._http.config.public(),
            **dataclasses.asdict(self.policy),
        }

    # -- fetch -------------------------------------------------------------------------

    def fetch(self, request: Mapping[str, Any], context: FetchContext) -> Iterable[RawPayload]:
        body = {k: v for k, v in request.items() if k != "window"}
        tickers = body.get("tickers")
        if isinstance(tickers, list) and any(isinstance(t, str) and "." in t for t in tickers):
            raise ConnectorError("Tiingo tickers use dashes, not dots (for example BRK-A)")
        try:
            parsed = TiingoEodRequest.model_validate(body)
        except ValueError:
            raise ConnectorError("the Tiingo EOD request is invalid") from None
        start, end = ingest_window(request)
        groups = ",".join(sorted(set(parsed.groups)))
        tickers = list(dict.fromkeys(t.lower() for t in parsed.tickers))
        params = {"startDate": start, "endDate": end, "format": "json"}
        bases = [f"/tiingo/daily/{quote(ticker, safe='')}" for ticker in tickers]
        self._http.preflight(
            len(tickers) * (2 if parsed.include_meta else 1),
            (self._http.reference(f"{b}/prices", params, {"groups": groups}) for b in bases),
        )
        with self._http.session() as client:
            for base in bases:
                path = f"{base}/prices"
                content = self._http.get(client, path, params)
                yield RawPayload(
                    reference=self._http.reference(path, params, {"groups": groups}),
                    content=content,
                    retrieved_at=context.now(),
                    media_type="application/json",
                )
                if parsed.include_meta:
                    content = self._http.get(client, base, {})
                    yield RawPayload(
                        reference=self._http.reference(base, {}),
                        content=content,
                        retrieved_at=context.now(),
                        media_type="application/json",
                    )

    # -- normalize ---------------------------------------------------------------------

    def normalize(self, payload: RawPayload) -> Iterable[Observation]:
        parts = urlsplit(payload.reference)
        match = _PATH.search(parts.path)
        if not match:
            raise ConnectorError("Tiingo EOD payload reference names no ticker")
        symbol = unquote(match.group(1)).upper()
        if not _SYMBOL.match(symbol):
            raise ConnectorError("Tiingo EOD payload reference names a bad ticker")
        try:
            document = json.loads(payload.content)
        except ValueError:
            raise ConnectorError("Tiingo EOD payload is not JSON") from None
        if match.group(2) is None:
            yield from _meta(symbol, document, payload.retrieved_at)
            return
        query = {k: v[-1] for k, v in parse_qs(parts.query).items()}
        fragment = {k: v[-1] for k, v in parse_qs(parts.fragment).items()}
        groups = [g for g in fragment.get("groups", "").split(",") if g]
        if not groups or any(g not in GROUPS for g in groups):
            raise ConnectorError("Tiingo EOD payload reference names no field groups")
        start, end = query.get("startDate", ""), query.get("endDate", "")
        if not isinstance(document, list):
            raise ConnectorError("Tiingo EOD payload is not a list of bars")
        yield from self._bars(symbol, document, groups, start, end, payload.retrieved_at)

    def _bars(self, symbol, bars, groups, start, end, retrieved_at) -> Iterable[Observation]:
        entity = f"tiingo:{symbol}"
        previous: str | None = None
        out: list[Observation] = []
        for bar in bars:
            try:
                day = _checked_day(bar, symbol, previous, start, end, adjusted="adjusted" in groups)
            except ConnectorError as failure:
                if self.policy.bad_rows == "halt" or failure.row_code is None:
                    raise
                marker = self._rejected(entity, bar, failure, retrieved_at)
                if marker is not None:
                    out.append(marker)
                continue
            previous = day
            timing = eod_known_at(day, retrieved_at, self.policy.eod_availability)
            if timing is None:
                if self.policy.unfinished_bars == "refuse":
                    raise ConnectorError(
                        f"the Tiingo bar for {symbol} on {day} was not finished when downloaded "
                        "(before its eod_availability time)"
                    )
                continue
            known_at, provisional = timing
            attributes = (("provisional", "true"),) if provisional else ()
            for group in groups:
                at = retrieved_at if group == "adjusted" else known_at
                for name, field in GROUP_FIELDS[group]:
                    value = bar.get(name)
                    if value is None:
                        continue  # JSON null writes no row; it is never stored as zero
                    out.append(
                        Observation(
                            entity=entity,
                            field=field,
                            event_time=f"{day}T00:00:00Z",
                            value=value,
                            dimension="1d",
                            source_known_at=at,
                            attributes=attributes,
                        )
                    )
        return out

    def _rejected(self, entity, bar, failure, retrieved_at) -> Observation | None:
        """The marker for a bar left out, on its own day when it names one, else on the
        download day. None for a bar that is not finished yet: it is dropped either way."""
        try:
            day = _bar_day(bar.get("date"), "") if isinstance(bar, dict) else None
        except ConnectorError:
            day = None
        if day is not None and self.policy.unfinished_bars == "drop":
            try:
                if eod_known_at(day, retrieved_at, self.policy.eod_availability) is None:
                    return None
            except ConnectorError:  # a day out of range is no reason to keep quiet
                pass
        return rejected_row(
            failure,
            bar,
            entity=entity,
            field=REJECTED_BAR,
            event_time=f"{day or retrieved_at[:10]}T00:00:00Z",
            dimension=f"1d:{row_digest(bar)[:16]}",
            known_at=retrieved_at,
        )


def _checked_day(
    bar: Any, symbol: str, previous: str | None, start: str, end: str, *, adjusted: bool
) -> str:
    """The day of a bar that passes every check."""
    if not isinstance(bar, dict):
        raise _bad("not_an_object", f"a Tiingo bar for {symbol} is not an object")
    day = _bar_day(bar.get("date"), symbol)
    if previous is not None and day <= previous:
        raise _bad("not_ascending", f"Tiingo bars for {symbol} are not in ascending date order")
    if not (start <= day <= end):
        raise _bad("outside_window", f"a Tiingo bar for {symbol} lies outside the window")
    _check_bar(bar, symbol, adjusted=adjusted)
    return day


def _bad(code: str, message: str) -> ConnectorError:
    return ConnectorError(message, row_code=code)


def _bar_day(text: Any, symbol: str) -> str:
    match = _BAR_DATE.match(text) if isinstance(text, str) else None
    if not match:
        raise _bad("bad_date", f"a Tiingo bar for {symbol} has a bad date")
    day, clock, fraction = match.group(1), match.group(2), match.group(3)
    if clock is not None and (clock != "00:00:00" or (fraction and set(fraction[1:]) != {"0"})):
        raise _bad("not_midnight", f"a Tiingo bar for {symbol} is not dated at midnight")
    try:
        date.fromisoformat(day)
    except ValueError:
        raise _bad("impossible_date", f"a Tiingo bar for {symbol} has an impossible date") from None
    return day


def _number(bar: Mapping[str, Any], name: str, symbol: str) -> float | None:
    value = bar.get(name)
    if value is None:
        return None
    try:
        usable = not isinstance(value, bool) and isinstance(value, int | float)
        usable = usable and math.isfinite(value)
    except OverflowError:  # an integer beyond any float
        usable = False
    if not usable:
        raise _bad("non_numeric", f"a Tiingo bar for {symbol} has a non-numeric {name}")
    return float(value)


def _check_bar(bar: Mapping[str, Any], symbol: str, *, adjusted: bool) -> None:
    """Check the raw prices and actions, and the ``adj*`` values only when they are stored."""
    for prefix in ("", "adj") if adjusted else ("",):

        def key(name: str, prefix: str = prefix) -> str:
            return prefix + name[0].upper() + name[1:] if prefix else name

        prices = {n: _number(bar, key(n), symbol) for n in ("open", "high", "low", "close")}
        for name, value in prices.items():
            if value is not None and value <= 0:
                raise _bad(
                    "non_positive_price",
                    f"a Tiingo bar for {symbol} has a non-positive {key(name)}",
                )
        low, high = prices["low"], prices["high"]
        if low is not None and high is not None and low > high:
            raise _bad("low_above_high", f"a Tiingo bar for {symbol} has its low above its high")
        for name in ("open", "close"):
            value = prices[name]
            if value is None:
                continue
            if (low is not None and value < low) or (high is not None and value > high):
                raise _bad(
                    "outside_low_high",
                    f"a Tiingo bar for {symbol} has {key(name)} outside low-high",
                )
        volume = _number(bar, key("volume"), symbol)
        if volume is not None and volume < 0:
            raise _bad(
                "negative_volume", f"a Tiingo bar for {symbol} has a negative {key('volume')}"
            )
    split = _number(bar, "splitFactor", symbol)
    if split is not None and split <= 0:
        raise _bad(
            "non_positive_split", f"a Tiingo bar for {symbol} has a non-positive splitFactor"
        )
    dividend = _number(bar, "divCash", symbol)
    if dividend is not None and dividend < 0:
        raise _bad("negative_dividend", f"a Tiingo bar for {symbol} has a negative divCash")


def _meta(symbol: str, document: Any, retrieved_at: str) -> Iterable[Observation]:
    if not isinstance(document, dict):
        raise ConnectorError(f"Tiingo meta payload for {symbol} is not an object")
    event_time = f"{retrieved_at[:10]}T00:00:00Z"
    for name, field in (*META_FIELDS, ("description", "meta.description_sha256")):
        value = document.get(name)
        if value is None:
            continue
        if not isinstance(value, str):
            raise ConnectorError(f"Tiingo meta {name} for {symbol} is not text")
        if field == "meta.description_sha256":
            value = hashlib.sha256(value.encode("utf-8")).hexdigest()
        elif _CONTROL.search(value):
            raise ConnectorError(f"Tiingo meta {name} for {symbol} holds a control character")
        yield Observation(
            entity=f"tiingo:{symbol}",
            field=field,
            event_time=event_time,
            value=value[:MAX_VALUE_TEXT],
            dimension="meta",
            source_known_at=retrieved_at,
        )
