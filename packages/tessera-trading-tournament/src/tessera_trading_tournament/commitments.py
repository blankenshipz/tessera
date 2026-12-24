"""Forecast files committed before the cutoff, kept as opaque canonical bytes.

The ledger records the bytes, their sha256 and a row count at its own clock's time. What a file
means is the validator's business: pass any callable that takes the bytes and returns a
:class:`ValidatedForecast`, or raises ``ValueError``. A file that arrives at or after the cutoff
is recorded as ``missed_cutoff`` and is no entry for that day.

A season pins one :class:`ForecastFormat` when it is registered. ``rows`` is this package's own
``name`` and ``forecast`` rows. ``tessera-trading-forecast-v1`` is the forecast package's file: a
header line, then one row per output. That format has no point output; its single value per
instrument is a ``rank_score``, and that is what a season can score. The reader here follows that
package's rules without importing it, except that it leaves to it the words a name may not use.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from tessera_trading_tournament.records import (
    TournamentRefused,
    canonical_json,
    check_names,
    check_time,
    omit_unset,
)

if TYPE_CHECKING:  # the ledger imports the outcome check, which imports this module
    from tessera_trading_tournament.season_ledger import SeasonLedger

ROWS_FORMAT = "rows"
FORECAST_FILE_FORMAT = "tessera-trading-forecast-v1"
FORMATS = (ROWS_FORMAT, FORECAST_FILE_FORMAT)

_FORECAST_HEADER = {"as_of", "format", "producer"}
_FORECAST_COLUMNS = {
    "as_of",
    "horizon",
    "instrument",
    "output_id",
    "output_type",
    "target",
    "value",
}
_FORECAST_QUANTILES = [
    "0.010",
    "0.025",
    *(f"{step * 0.05:.3f}" for step in range(1, 20)),
    "0.975",
    "0.990",
]
_FORECAST_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_FORECAST_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
_FORECAST_INSTRUMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/^=+-]{0,127}")


@dataclass(frozen=True)
class ForecastFormat:
    """The forecast files a season reads. A ``tessera-trading-forecast-v1`` file can forecast
    several targets and horizons, so the season names the one that every entry is scored on."""

    format: str = ROWS_FORMAT
    target: str | None = None
    horizon: int | None = None  # in sessions

    def __post_init__(self) -> None:
        if self.format not in FORMATS:
            problem = f"format must be one of {list(FORMATS)}"
        elif self.format == ROWS_FORMAT:
            named = self.target is not None or self.horizon is not None
            problem = "rows have no target or horizon" if named else None
        elif not _matches(_FORECAST_NAME, self.target) or not _is_horizon(self.horizon):
            problem = (
                f"{FORECAST_FILE_FORMAT} needs a lower-case target and a horizon of at least 1"
            )
        else:
            problem = None
        if problem:
            raise TournamentRefused("forecast_format_invalid", problem)

    def to_dict(self) -> dict[str, Any]:
        body = {"format": self.format, "target": self.target, "horizon": self.horizon}
        return omit_unset(body, "target", "horizon")


@dataclass(frozen=True)
class ValidatedForecast:
    """What a validator found. Without ``names`` the file's coverage is unknown, and an unknown
    coverage never counts as covered. ``as_of`` is the file's information cutoff, if it has one."""

    row_count: int
    names: tuple[str, ...] | None = None
    as_of: str | None = None


Validator = Callable[[bytes], ValidatedForecast]


def _matches(pattern: re.Pattern[str], value: Any) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _is_horizon(value: Any) -> bool:
    return type(value) is int and value >= 1


def forecast_time(value: Any, where: str) -> str:
    """A ``YYYY-MM-DDTHH:MM:SSZ`` time as this package's fixed-width UTC text."""
    if not _matches(_FORECAST_TIME, value):
        raise TournamentRefused("invalid_time", f"{where} must be written YYYY-MM-DDTHH:MM:SSZ")
    return check_time(value, where)


def forecast_bytes(rows: Sequence[Mapping[str, Any]]) -> bytes:
    """Rows as canonical JSON lines, the form :func:`validate_rows` accepts."""
    return "".join(canonical_json(row) + "\n" for row in rows).encode("ascii")


def read_rows(content: bytes) -> list[dict[str, Any]]:
    """The rows of canonical JSON lines; refuses any other spelling of the same rows."""
    try:
        rows = [json.loads(line) for line in content.decode("ascii").splitlines()]
    except ValueError:
        raise TournamentRefused("forecast_invalid", "not canonical JSON lines") from None
    if not rows or not all(isinstance(row, dict) and row for row in rows):
        raise TournamentRefused("forecast_invalid", "a file needs at least one non-empty row")
    if forecast_bytes(rows) != content:
        raise TournamentRefused("forecast_invalid", "the rows are not in canonical form")
    return rows


def validate_rows(content: bytes) -> ValidatedForecast:
    """The default validator: canonical JSON lines, with unique names when rows carry ``name``."""
    rows = read_rows(content)
    if not any("name" in row for row in rows):
        return ValidatedForecast(len(rows))
    return ValidatedForecast(len(rows), check_names([row.get("name") for row in rows], "name"))


def _forecast_row_problem(row: Any, as_of: str) -> str | None:
    if not isinstance(row, dict) or set(row) != _FORECAST_COLUMNS:
        return f"a row has exactly {sorted(_FORECAST_COLUMNS)}"
    if row["as_of"] != as_of:
        return "its as_of is not the header's"
    if not _matches(_FORECAST_INSTRUMENT, row["instrument"]):
        return "instrument is not an instrument id"
    if not _matches(_FORECAST_NAME, row["target"]):
        return "target is not a lower-case name"
    if not _is_horizon(row["horizon"]):
        return "horizon is not a positive whole number"
    if row["output_type"] not in ("rank_score", "quantile", "sample"):
        return "output_type must be rank_score, quantile or sample"
    value = row["value"]
    if type(value) is not float or not math.isfinite(value) or str(value) == "-0.0":
        return "value must be a finite number in canonical float form"
    return None


def read_forecast_file(content: bytes) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The header and rows of a canonical ``tessera-trading-forecast-v1`` file."""

    def invalid(detail: str) -> TournamentRefused:
        return TournamentRefused("forecast_invalid", detail)

    try:
        text = content.decode("ascii").removesuffix("\n")
        header, *rows = [json.loads(line) for line in text.split("\n")]
    except (ValueError, RecursionError):
        raise invalid("not canonical JSON lines") from None
    if not isinstance(header, dict) or header.get("format") != FORECAST_FILE_FORMAT:
        raise TournamentRefused(
            "forecast_format_mismatch", f"the first line is not a {FORECAST_FILE_FORMAT} header"
        )
    if set(header) - {"synthetic"} != _FORECAST_HEADER or header.get("synthetic", True) is not True:
        raise invalid(
            f"the header has {sorted(_FORECAST_HEADER)} and maybe synthetic, which is true"
        )
    if not _matches(_FORECAST_NAME, header["producer"]):
        raise invalid("producer is not a lower-case name")
    try:
        forecast_time(header["as_of"], "as_of")
    except TournamentRefused as error:
        raise invalid(error.detail) from None
    if not rows:
        raise invalid("a file needs at least one row")
    order, groups = [], {}
    for number, row in enumerate(rows, start=2):
        problem = _forecast_row_problem(row, header["as_of"])
        if problem:
            raise invalid(f"line {number}: {problem}")
        key = (row["instrument"], row["target"], row["horizon"], row["output_type"])
        order.append(key)
        groups.setdefault(key, []).append(row)
    if order != sorted(order):
        raise invalid("the rows are not in canonical order")
    for key, members in groups.items():
        expected = {
            "rank_score": ["score"],
            "quantile": _FORECAST_QUANTILES,
            "sample": [str(index) for index in range(len(members))],
        }[key[3]]
        if [row["output_id"] for row in members] != expected:
            raise invalid(f"{key}: output ids are repeated, missing, unknown or out of order")
        values = [row["value"] for row in members]
        if key[3] == "quantile" and values != sorted(values):
            raise invalid(f"{key}: quantile values must not decrease")
    if forecast_bytes([header, *rows]) != content:
        raise invalid("the file is not in canonical form")
    return header, rows


def forecast_rank_scores(
    content: bytes, season_format: ForecastFormat
) -> tuple[ValidatedForecast, dict[str, float]]:
    """What the file holds, and its rank score per instrument for the season's target and horizon.

    Quantiles and samples are never reduced to one number here: which number to take is the
    forecaster's choice, so a file with nothing else for that target and horizon is refused."""
    header, rows = read_forecast_file(content)
    if "synthetic" in header:
        raise TournamentRefused("synthetic_forecast_refused", "made-up data is no season entry")
    where = f"{season_format.target} at horizon {season_format.horizon}"
    wanted = (season_format.target, season_format.horizon)
    head = [row for row in rows if (row["target"], row["horizon"]) == wanted]
    if not head:
        raise TournamentRefused("forecast_head_missing", f"the file does not forecast {where}")
    scores = {r["instrument"]: r["value"] for r in head if r["output_type"] == "rank_score"}
    if not scores:
        raise TournamentRefused(
            "forecast_output_unsupported", f"the file has no rank_score for {where}"
        )
    return ValidatedForecast(len(rows), tuple(sorted(scores)), header["as_of"]), scores


def season_validator(season_format: ForecastFormat) -> Validator:
    if season_format.format == FORECAST_FILE_FORMAT:
        return lambda content: forecast_rank_scores(content, season_format)[0]
    return validate_rows


def commit_forecast(
    ledger: SeasonLedger,
    contestant_id: str,
    trading_date: str,
    content: bytes,
    *,
    universe: Sequence[str],
    validator: Validator | None = None,
    record_missed: bool = True,
) -> dict[str, Any]:
    """Commit one contestant's file for one day. The season's format gives the ``validator``
    unless one is passed.

    ``universe`` states what the file was made for. It must hold the names pinned when the
    season was registered, in any order; coverage is always counted on the pinned names.
    Returns the recorded row; its ``status`` is ``committed`` or ``missed_cutoff``. An invalid
    file is refused without a record, so it can be corrected before the cutoff. With
    ``record_missed`` false a late file is refused (``missed_cutoff``) and leaves no row either."""
    if not isinstance(content, bytes) or not content:
        raise TournamentRefused("forecast_invalid", "a forecast file is non-empty bytes")
    members = check_names(universe, "universe")

    def prepare() -> dict[str, Any]:
        try:
            found = (validator or season_validator(ledger.forecast_format))(content)
        except TournamentRefused:
            raise
        except ValueError as error:
            raise TournamentRefused("forecast_invalid", str(error)) from error
        if (
            not isinstance(found, ValidatedForecast)
            or isinstance(found.row_count, bool)
            or not isinstance(found.row_count, int)
            or found.row_count < 1
        ):
            raise TournamentRefused(
                "forecast_invalid", "the validator must return a ValidatedForecast with rows"
            )
        fields: dict[str, Any] = {"row_count": found.row_count}
        if found.names is not None:
            fields["covered_count"] = len(set(found.names) & set(members))
        if found.as_of is not None:
            if check_time(found.as_of, "as_of") > ledger.now():
                raise TournamentRefused(
                    "forecast_as_of_in_future", f"it uses data up to {found.as_of}, still to come"
                )
            fields["as_of"] = found.as_of
        return fields

    return ledger.add_commitment(
        contestant_id, trading_date, content, members, prepare, record_missed=record_missed
    )
