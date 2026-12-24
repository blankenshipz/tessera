"""Everything one decision may use, checked against one information cutoff.

``DecisionInputs`` holds the forecast rows of one as-of time, the trailing returns and, for a
calibrated rank mapping, past scored forecasts. Anything known after ``as_of``, the cutoff, is
refused, not dropped. The forecast may be older than the cutoff: ``forecast_as_of`` is its own time.
Iterating over the inputs gives the forecast rows, which is how the book reads names from them.

Forecast rows have the seven columns of the ``tessera-trading-forecast`` format. Horizons are 1
session (required) and 5 sessions (optional), each a direct output. ``sample`` rows are counted
and not used.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date
from functools import cached_property
from typing import Any

from ._canon import FrozenDict, PolicyError, digest, finite, utc

INPUT_INVALID = "forecast_input_invalid"
FUTURE_DATED = "future_dated_input"
MIXED_PERIODS = "mixed_forecast_periods"
MIXED_TARGETS = "mixed_forecast_targets"
FORECAST_PACKAGE_ABSENT = "forecast_package_absent"

HORIZONS = (1, 5)
COLUMNS = ("as_of", "instrument", "target", "horizon", "output_type", "output_id", "value")
#: Levels a quantile forecast must include. Other levels are checked for order and not used.
LOW_LEVEL, MEDIAN_LEVEL, HIGH_LEVEL = "0.100", "0.500", "0.900"
#: Largest size of a return, as a fraction. Beyond it a value is a data error, and its square could
#: overflow. Rank scores are only ranked, so they have no such bound.
RETURN_LIMIT = 1000.0
#: UTC time of day from which a forecast is taken as made after the close, so that its first session
#: is a later day's. Half an hour before the 18:00 UTC early close of US winter.
POST_CLOSE_UTC = "17:30:00"


@dataclass(frozen=True)
class InputRow:
    as_of: str
    instrument: str
    target: str
    horizon: int
    output_type: str
    output_id: str
    value: float


def _name(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value or not value.isascii():
        raise PolicyError(INPUT_INVALID, f"{name} must be a non-empty ASCII string")
    return value


def _row(record: Any) -> InputRow:
    if isinstance(record, Mapping):
        if set(record) != set(COLUMNS):
            raise PolicyError(INPUT_INVALID, f"a forecast row has exactly the columns {COLUMNS}")
        values = dict(record)
    else:
        try:
            values = {name: getattr(record, name) for name in COLUMNS}
        except AttributeError as error:
            raise PolicyError(INPUT_INVALID, f"a forecast row lacks a column: {error}") from None
    utc(values["as_of"], "a row's as_of", INPUT_INVALID)
    for name in ("instrument", "target", "output_id"):
        _name(values[name], name)
    if type(values["horizon"]) is not int or values["horizon"] not in HORIZONS:
        raise PolicyError(INPUT_INVALID, f"horizon must be one of {HORIZONS} sessions")
    kind, output_id = values["output_type"], values["output_id"]
    if kind == "quantile":
        try:
            known = f"{float(output_id):.3f}" == output_id and 0.0 < float(output_id) < 1.0
        except ValueError:
            known = False
    else:
        known = (kind == "rank_score" and output_id == "score") or (
            kind == "sample" and output_id.isdigit()
        )
    if not known:
        raise PolicyError(INPUT_INVALID, f"{output_id!r} is not an output id of {kind!r}")
    bound = RETURN_LIMIT if kind == "quantile" else None
    values["value"] = finite(
        values["value"],
        "a forecast value",
        INPUT_INVALID,
        low=None if bound is None else -bound,
        high=bound,
    )
    return InputRow(**values)


@dataclass(frozen=True)
class ReturnHistory:
    """Trailing one-session returns, oldest first. ``known_at[j]`` is when column ``j`` became
    known. A missing return is None, never 0."""

    known_at: tuple[str, ...]
    returns: Mapping[str, tuple[float | None, ...]]

    def __post_init__(self) -> None:
        times = tuple(utc(t, "known_at", INPUT_INVALID) for t in self.known_at)
        if any(b <= a for a, b in zip(times, times[1:], strict=False)):
            raise PolicyError(INPUT_INVALID, "known_at must increase")
        checked = {}
        for name in sorted(_name(n, "a history name") for n in self.returns):
            series = tuple(
                None
                if r is None
                else finite(r, f"a return of {name!r}", INPUT_INVALID, low=-1.0, high=RETURN_LIMIT)
                for r in self.returns[name]
            )
            if len(series) != len(times):
                raise PolicyError(INPUT_INVALID, f"{name!r} needs one return or None a session")
            checked[name] = series
        object.__setattr__(self, "known_at", times)
        object.__setattr__(self, "returns", FrozenDict(checked))


@dataclass(frozen=True)
class ScoredOutcome:
    """One past rank score and what was then realized over its horizon.

    A forecast made before ``POST_CLOSE_UTC`` may count that day's session as its first, so
    ``horizon`` sessions can end ``horizon - 1`` calendar days later. One made at or after it starts
    with a later session and needs ``horizon`` days. An outcome dated as known sooner, or not after
    its forecast, is refused. This is a lower bound, without a trading calendar: it does not know
    weekends, holidays or the day's actual close."""

    instrument: str
    horizon: int
    as_of: str
    known_at: str  # when the realized return became known
    score: float
    realized_return: float

    def __post_init__(self) -> None:
        _name(self.instrument, "instrument")
        if type(self.horizon) is not int or self.horizon not in HORIZONS:
            raise PolicyError(INPUT_INVALID, f"horizon must be one of {HORIZONS} sessions")
        utc(self.as_of, "as_of", INPUT_INVALID)
        if utc(self.known_at, "known_at", INPUT_INVALID) <= self.as_of:
            raise PolicyError(INPUT_INVALID, "an outcome is known after its forecast")
        waited = date.fromisoformat(self.known_at[:10]) - date.fromisoformat(self.as_of[:10])
        post_close = self.as_of[11:19] >= POST_CLOSE_UTC
        if waited.days < (self.horizon if post_close else self.horizon - 1):
            raise PolicyError(
                INPUT_INVALID,
                f"a {self.horizon}-session outcome cannot be known {waited.days} days after its "
                "forecast",
            )
        object.__setattr__(self, "score", finite(self.score, "score", INPUT_INVALID))
        realized = finite(
            self.realized_return,
            "realized_return",
            INPUT_INVALID,
            low=-RETURN_LIMIT,
            high=RETURN_LIMIT,
        )
        object.__setattr__(self, "realized_return", realized)


@dataclass(frozen=True)
class DecisionInputs:
    as_of: str  # the information cutoff; the forecast's own time is ``forecast_as_of``
    rows: tuple[InputRow, ...]
    history: ReturnHistory
    outcomes: tuple[ScoredOutcome, ...] = field(default=())
    synthetic: bool = False

    def __post_init__(self) -> None:
        utc(self.as_of, "as_of", INPUT_INVALID)
        if not isinstance(self.synthetic, bool):
            raise PolicyError(INPUT_INVALID, "synthetic must be true or false")
        if not isinstance(self.history, ReturnHistory):
            raise PolicyError(INPUT_INVALID, "history must be a ReturnHistory")
        rows = [_row(record) for record in self.rows]
        if not rows:
            raise PolicyError(INPUT_INVALID, "a decision needs at least one forecast row")
        if late := max((r.as_of for r in rows if r.as_of > self.as_of), default=None):
            raise PolicyError(FUTURE_DATED, f"a forecast row is dated {late}, after {self.as_of}")
        if len({r.as_of for r in rows}) > 1:
            raise PolicyError(MIXED_PERIODS, "forecast rows of more than one as-of time")
        if len({r.target for r in rows}) > 1:
            raise PolicyError(MIXED_TARGETS, "forecast rows of more than one target")
        if self.history.known_at and self.history.known_at[-1] > self.as_of:
            raise PolicyError(
                FUTURE_DATED, f"a return is known at {self.history.known_at[-1]}, after the cutoff"
            )
        outcomes = tuple(
            sorted(self.outcomes, key=lambda o: (o.horizon, o.as_of, o.instrument, o.known_at))
        )
        if late := max((o.known_at for o in outcomes if o.known_at > self.as_of), default=None):
            raise PolicyError(FUTURE_DATED, f"an outcome is known at {late}, after the cutoff")
        if len({(o.horizon, o.as_of, o.instrument) for o in outcomes}) != len(outcomes):
            raise PolicyError(INPUT_INVALID, "two outcomes for one forecast")
        rows.sort(
            key=lambda r: (r.instrument, r.horizon, r.output_type, len(r.output_id), r.output_id)
        )
        object.__setattr__(self, "rows", tuple(rows))
        object.__setattr__(self, "outcomes", outcomes)
        self._check_coverage()

    def _check_coverage(self) -> None:
        seen = {(r.instrument, r.horizon, r.output_type, r.output_id) for r in self.rows}
        if len(seen) != len(self.rows):
            raise PolicyError(INPUT_INVALID, "two rows for one output")
        for (name, horizon), grid in self._grids.items():
            if not {LOW_LEVEL, MEDIAN_LEVEL, HIGH_LEVEL} <= set(grid):
                raise PolicyError(INPUT_INVALID, f"{name!r} h{horizon} lacks a needed quantile")
            values = [grid[level] for level in sorted(grid)]
            if any(b < a for a, b in zip(values, values[1:], strict=False)):
                raise PolicyError(INPUT_INVALID, f"{name!r} h{horizon} has crossing quantiles")
        if not self.names:
            raise PolicyError(INPUT_INVALID, "a decision needs a 1-session forecast")
        for horizon in HORIZONS:
            for covered in (set(self.scores(horizon)), set(self.quantiles(horizon))):
                if covered and covered != set(self.names):
                    raise PolicyError(
                        INPUT_INVALID, "every horizon and output type must cover the same names"
                    )

    def __iter__(self) -> Iterator[InputRow]:
        return iter(self.rows)

    @property
    def forecast_as_of(self) -> str:
        """When the forecast was made: the one ``as_of`` of its rows, at or before the cutoff."""
        return self.rows[0].as_of

    @cached_property
    def _grids(self) -> dict[tuple[str, int], dict[str, float]]:
        grids: dict[tuple[str, int], dict[str, float]] = {}
        for r in self.rows:
            if r.output_type == "quantile":
                grids.setdefault((r.instrument, r.horizon), {})[r.output_id] = r.value
        return grids

    @cached_property
    def names(self) -> tuple[str, ...]:
        """The names with a 1-session rank score or quantiles, sorted."""
        used = ("rank_score", "quantile")
        return tuple(
            sorted({r.instrument for r in self.rows if r.horizon == 1 and r.output_type in used})
        )

    def scores(self, horizon: int) -> dict[str, float]:
        return {
            r.instrument: r.value
            for r in self.rows
            if r.horizon == horizon and r.output_type == "rank_score"
        }

    def quantiles(self, horizon: int) -> dict[str, tuple[float, float, float]]:
        """``{name: (10%, 50%, 90%)}``."""
        return {
            name: (grid[LOW_LEVEL], grid[MEDIAN_LEVEL], grid[HIGH_LEVEL])
            for (name, h), grid in self._grids.items()
            if h == horizon
        }

    @property
    def ignored_samples(self) -> int:
        return sum(r.output_type == "sample" for r in self.rows)

    @cached_property
    def inputs_digest(self) -> str:
        return digest(self)


def inputs_from_forecast_file(
    content: bytes, history: ReturnHistory, *, as_of: str, outcomes: Iterable[ScoredOutcome] = ()
) -> DecisionInputs:
    """Inputs from the canonical bytes of a ``tessera-trading-forecast`` file. That package does
    the reading, and its own refusals come through unchanged."""
    try:
        from tessera_trading_forecast.records import parse_forecast_bytes
    except ImportError as error:
        raise PolicyError(
            FORECAST_PACKAGE_ABSENT, "tessera-trading-forecast is not installed"
        ) from error
    file = parse_forecast_bytes(content)
    return DecisionInputs(as_of, file.rows, history, tuple(outcomes), file.synthetic)
