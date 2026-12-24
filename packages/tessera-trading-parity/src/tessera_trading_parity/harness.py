"""Run a model's training path and its serving path on one panel and compare the forecasts.

The training path gets one :class:`Chunk`: the panel as cut at the chunk's last decision time.
The serving path gets one :class:`ServingDay` at a time, whose rows come from
``build_single_date``, so the two paths share no row selection. Neither is given the panel's
planted ``truth``.
"""

from __future__ import annotations

import copy
import math
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from tessera_trading_panel import Panel, PanelRefused, build_batch, build_single_date

from .spec import ParityRefused, canonical_bytes

Forecast = Mapping[str, float]
"""``{entity: rank score}`` made at one session's decision time, for the next session."""
SessionForecasts = Mapping[str, Forecast]
"""``{session: forecast}``, keyed by the session the forecast is made at."""
FeatureRows = list[dict[str, Any]]


@dataclass(frozen=True)
class Chunk:
    """What the training path may see: ``sessions``, in calendar order, and a panel that ends at
    the last of them. Build it with :meth:`of`; a panel with later data or ``truth`` is refused."""

    panel: Panel
    sessions: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "sessions", _check_sessions(self.panel, self.sessions))
        last = self.panel.stamps[-1]
        if last.session != self.sessions[-1] or self.panel.as_of != last.decision_time:
            raise ParityRefused("chunk_sees_future", f"the panel runs past {self.sessions[-1]}")
        if self.panel.truth is not None:
            raise ParityRefused("chunk_sees_truth", "the panel still holds its planted truth")

    @classmethod
    def of(cls, panel: Panel, sessions: Iterable[str] | None = None) -> Chunk:
        """The chunk of ``sessions`` (default: all), with everything known later cut away."""
        chosen = _check_sessions(panel, panel.sessions if sessions is None else sessions)
        return cls(panel.truncated(chosen[-1]), chosen)

    def rows(self) -> dict[str, FeatureRows]:
        """``{session: feature rows}`` for the chunk, built in one batch."""
        return build_batch(self.panel, self.sessions)


@dataclass(frozen=True)
class ServingDay:
    """What the serving path may see of one session: its feature rows at its decision time."""

    session: str
    rows: FeatureRows


@runtime_checkable
class ForecastPaths(Protocol):
    """A model with both modes. ``isinstance`` checks only that the methods exist."""

    def train_path(self, chunk: Chunk) -> SessionForecasts:
        """A forecast for every session of the chunk; an empty one where nothing is scored."""
        ...

    def initial_state(self) -> Any:
        """The state before the first served session."""
        ...

    def serve_path(self, state: Any, session: ServingDay) -> tuple[Forecast, Any]:
        """``(forecast, new state)``; called once per session, in calendar order."""
        ...


@dataclass(frozen=True)
class PathOutputs:
    """Both paths' forecasts, each with an entry for every one of ``sessions``."""

    input_digest: str
    sessions: tuple[str, ...]
    train: dict[str, dict[str, float]]
    serve: dict[str, dict[str, float]]

    def aligned(self) -> Iterator[tuple[str, dict[str, float], dict[str, float]]]:
        """``(session, training forecast, serving forecast)`` in calendar order."""
        for session in self.sessions:
            yield session, self.train[session], self.serve[session]

    def canonical_bytes(self) -> bytes:
        """Floats are written in full, so equal bytes mean bitwise equal forecasts."""
        return canonical_bytes(
            {
                "input_digest": self.input_digest,
                "sessions": list(self.sessions),
                "train": self.train,
                "serve": self.serve,
            }
        )


@dataclass(frozen=True)
class Rerun:
    """How a second run differs from the recorded one: ``max_abs_difference`` is the largest over
    both paths, each compared with itself, and infinite if a forecast was made in only one run."""

    bitwise_equal: bool
    max_abs_difference: float


def input_digest(panel: Panel) -> str:
    """The digest that identifies a comparison's input: the whole panel's own."""
    return panel.digest


def run_paths(
    model: ForecastPaths, panel: Panel, sessions: Iterable[str] | None = None
) -> PathOutputs:
    """Forecast ``sessions`` (default: all) in both modes.

    Each path runs on its own copy of ``model``, so neither can replay what the other stored on
    it. A training path that leaves out a session or adds one is refused."""
    if not isinstance(model, ForecastPaths):
        raise ParityRefused("model_invalid", f"{type(model).__name__} is not a ForecastPaths")
    chunk = Chunk.of(panel, sessions)
    trained = copy.deepcopy(model).train_path(chunk)
    if not isinstance(trained, Mapping) or set(trained) != set(chunk.sessions):
        raise ParityRefused(
            "forecast_sessions_mismatch", "train_path must return exactly the chunk's sessions"
        )
    train = {name: _check_forecast(trained[name], f"train {name}") for name in chunk.sessions}

    server = copy.deepcopy(model)
    state = server.initial_state()
    serve: dict[str, dict[str, float]] = {}
    for name in chunk.sessions:
        day = ServingDay(name, build_single_date(panel, name))
        forecast, state = server.serve_path(state, day)
        serve[name] = _check_forecast(forecast, f"serve {name}")
    return PathOutputs(input_digest(panel), chunk.sessions, train, serve)


def missing_pairs(train: SessionForecasts, serve: SessionForecasts) -> tuple[tuple[str, str], ...]:
    """The ``(session, entity)`` pairs that only one path forecast, sorted."""
    return tuple(sorted(_pairs(train) ^ _pairs(serve)))


def max_abs_difference(train: SessionForecasts, serve: SessionForecasts) -> float:
    """The largest ``|train - serve|`` over every ``(session, entity)`` pair in either path.

    A pair that only one path forecast makes the result infinite. Spec tolerances are finite, so
    it can never pass; :func:`missing_pairs` names the pairs. Two paths with no forecast at all
    are refused, since a difference of 0 would then be evidence of nothing."""
    left, right = (
        {name: _check_forecast(forecast, name) for name, forecast in path.items()}
        for path in (train, serve)
    )
    pairs = _pairs(left) | _pairs(right)
    if not pairs:
        raise ParityRefused("forecasts_empty", "neither path forecast anything")
    if missing_pairs(left, right):
        return math.inf
    return max(abs(left[name][entity] - right[name][entity]) for name, entity in pairs)


def rerun_paths(
    recorded: PathOutputs, model_factory: Callable[[], ForecastPaths], panel: Panel
) -> PathOutputs:
    """Run both paths again on the input of ``recorded``, the run whose figures are kept.

    The rerun has a new model and a panel reloaded from the canonical bytes. It shares this
    process, so a dependence on something fixed per process, such as string hashing, is not
    caught."""
    reloaded = Panel.from_bytes(panel.canonical_bytes())
    if input_digest(reloaded) != recorded.input_digest:
        raise ParityRefused("input_digest_mismatch", "the reloaded panel is not the recorded input")
    return run_paths(model_factory(), reloaded, recorded.sessions)


def compare_rerun(recorded: PathOutputs, again: PathOutputs) -> Rerun:
    """How the forecasts of ``again``, from :func:`rerun_paths`, differ from ``recorded``'s.

    A small difference can still reverse a ranking; :func:`~.flips.rerun_flips` counts that."""
    return Rerun(
        bitwise_equal=again.canonical_bytes() == recorded.canonical_bytes(),
        max_abs_difference=max_abs_difference(_by_path(recorded), _by_path(again)),
    )


def _by_path(outputs: PathOutputs) -> dict[str, dict[str, float]]:
    """Both paths in one mapping, so a rerun is compared path by path in one call."""
    return {
        f"{path} {session}": forecast
        for path, forecasts in (("train", outputs.train), ("serve", outputs.serve))
        for session, forecast in forecasts.items()
    }


def _pairs(path: SessionForecasts) -> set[tuple[str, str]]:
    return {(session, entity) for session, forecast in path.items() for entity in forecast}


def _check_sessions(panel: Panel, sessions: Iterable[str]) -> tuple[str, ...]:
    chosen = tuple(sessions)
    if not chosen:
        raise ParityRefused("sessions_invalid", "no sessions")
    try:
        indices = [panel.index(session) for session in chosen]
    except PanelRefused as error:
        raise ParityRefused("sessions_invalid", error.detail) from None
    if any(after <= before for before, after in zip(indices, indices[1:], strict=False)):
        raise ParityRefused("sessions_invalid", "sessions must be in calendar order, each once")
    return chosen


def _check_forecast(forecast: Any, where: str) -> dict[str, float]:
    if not isinstance(forecast, Mapping):
        raise ParityRefused("forecast_invalid", f"{where} is not a mapping")
    out: dict[str, float] = {}
    for entity, value in forecast.items():
        if not isinstance(entity, str):
            raise ParityRefused("forecast_invalid", f"{where}: {entity!r} is not an entity name")
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ParityRefused("forecast_invalid", f"{where} {entity} is not a number")
        try:
            number = float(value)
        except OverflowError:
            number = math.inf
        if not math.isfinite(number):
            raise ParityRefused("forecast_not_finite", f"{where} {entity} is {number}")
        out[entity] = number
    return out
