"""Measure (b): the rank-buffer decisions that differ between the two paths' forecasts, and
between a run and its rerun.

Each path gets its own planner and its own book, empty at the first session, and carries that
book forward. Both see the same dollar volumes and limits, so only the forecasts can make their
decisions differ. A flip also changes the book later sessions start from, so one flip can cause
more; each is counted.

Held names are given a return of zero, so the books do not drift with prices. No name is marked
halted or delisted: a held name that has no forecast at a session exits, in both paths alike.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from tessera_trading_book import (
    BookLimits,
    BookState,
    Decision,
    MarketInputs,
    PlannerConfig,
    PlanningState,
    RankBufferPlanner,
)
from tessera_trading_panel import Panel, build_universes

from .harness import PathOutputs, SessionForecasts, _check_forecast, input_digest
from .spec import ParityRefused

ONE_PATH_ONLY = "one_path_only"
FLIP_KINDS = (*(choice.value for choice in Decision), ONE_PATH_ONLY)
RERUN_PATHS = ("train", "serve")
SessionVolumes = Mapping[str, Mapping[str, float]]
"""``{session: {entity: trailing dollar volume}}``, known at the session's decision time."""


@dataclass(frozen=True)
class Flip:
    """One name's differing decision at one session. None: that path has no decision on it."""

    session: str
    entity: str
    train: Decision | None
    serve: Decision | None

    @property
    def kind(self) -> str:
        """The training path's decision, or ``one_path_only`` when either path has none."""
        if self.train is None or self.serve is None:
            return ONE_PATH_ONLY
        return self.train.value


@dataclass(frozen=True)
class FlipReport:
    """``flips`` are ordered by session, then entity. ``compared`` counts the (session, entity)
    pairs on which at least one path decided: with 0 of them, 0 flips is evidence of nothing."""

    sessions: tuple[str, ...]
    compared: int
    flips: tuple[Flip, ...]

    @property
    def count(self) -> int:
        return len(self.flips)

    @property
    def by_kind(self) -> dict[str, int]:
        """Flips per kind, every kind listed. They sum to ``count``."""
        counts = dict.fromkeys(FLIP_KINDS, 0)
        for flip in self.flips:
            counts[flip.kind] += 1
        return counts

    @property
    def by_session(self) -> dict[str, int]:
        """Flips per session, every session listed."""
        counts = dict.fromkeys(self.sessions, 0)
        for flip in self.flips:
            counts[flip.session] += 1
        return counts

    def to_dict(self) -> dict[str, Any]:
        """JSON types only."""
        return {
            "count": self.count,
            "compared": self.compared,
            "by_kind": self.by_kind,
            "by_session": self.by_session,
            "flips": [
                {
                    "session": flip.session,
                    "entity": flip.entity,
                    "train": None if flip.train is None else flip.train.value,
                    "serve": None if flip.serve is None else flip.serve.value,
                }
                for flip in self.flips
            ],
        }


def path_decisions(
    forecasts: SessionForecasts,
    dollar_volume: SessionVolumes,
    config: PlannerConfig,
    limits: BookLimits | None = None,
) -> dict[str, dict[str, Decision]]:
    """``{session: {entity: decision}}`` for one path, planned in date order from an empty book."""
    limits = BookLimits() if limits is None else limits
    planner, book = RankBufferPlanner(config), BookState()
    out: dict[str, dict[str, Decision]] = {}
    for session in sorted(forecasts):
        if session not in dollar_volume:
            raise ParityRefused("dollar_volume_missing", f"no dollar volume for {session}")
        scores = _check_forecast(forecasts[session], session)
        # The planner needs a return for every held name; zero leaves the weights undrifted.
        market = MarketInputs(dollar_volume[session], returns=dict.fromkeys(book.weights, 0.0))
        state = PlanningState(session, book, market)
        plan = planner.plan(scores, state, limits)
        out[session], book = dict(plan.decisions), plan.next_state
    return out


def flip_measure(
    train_forecasts_by_session: SessionForecasts,
    serve_forecasts_by_session: SessionForecasts,
    dollar_volume: SessionVolumes,
    config: PlannerConfig,
    limits: BookLimits | None = None,
) -> FlipReport:
    """Plan both paths and compare their decisions. A name neither path decides on is no flip.

    Both paths must cover the same sessions, and at least one must forecast something. A name
    without a positive dollar volume cannot be held, so its forecast only takes up a rank."""
    train, serve = train_forecasts_by_session, serve_forecasts_by_session
    if set(train) != set(serve):
        raise ParityRefused("forecast_sessions_mismatch", "the paths cover different sessions")
    if not any(train.values()) and not any(serve.values()):
        raise ParityRefused("forecasts_empty", "neither path forecast anything")
    left = path_decisions(train, dollar_volume, config, limits)
    # The planner is deterministic, so equal input is planned once. repr also compares the order of
    # the entries and every bit of a float, so nothing the planner could see is taken for equal.
    same = repr(train) == repr(serve)
    right = left if same else path_decisions(serve, dollar_volume, config, limits)
    flips: list[Flip] = []
    compared = 0
    for session, trained in left.items():
        served = right[session]
        entities = sorted({*trained, *served})
        compared += len(entities)
        for entity in entities:
            pair = trained.get(entity), served.get(entity)
            if pair[0] != pair[1]:
                flips.append(Flip(session, entity, *pair))
    return FlipReport(tuple(left), compared, tuple(flips))


def panel_dollar_volume(panel: Panel, sessions: tuple[str, ...]) -> dict[str, dict[str, float]]:
    """Each session's universe members with their trailing dollar volume, from the rows known at
    its decision time. These are the same universes the feature rows are built for."""
    return {
        session: {member.entity: member.dollar_volume for member in universe.members}
        for session, universe in build_universes(panel, sessions).items()
    }


def flips_between_paths(
    outputs: PathOutputs,
    panel: Panel,
    config: PlannerConfig,
    limits: BookLimits | None = None,
) -> FlipReport:
    """The flips between a harness run's two paths. ``panel`` must be the one it ran on."""
    if input_digest(panel) != outputs.input_digest:
        raise ParityRefused("input_digest_mismatch", "the outputs are from another panel")
    volumes = panel_dollar_volume(panel, outputs.sessions)
    return flip_measure(outputs.train, outputs.serve, volumes, config, limits)


def rerun_flips(
    recorded: PathOutputs,
    again: PathOutputs,
    panel: Panel,
    config: PlannerConfig,
    limits: BookLimits | None = None,
) -> dict[str, FlipReport]:
    """``{"train": report, "serve": report}``: each path's decisions in ``recorded`` against the
    same path's in ``again``. In a report's flips, ``train`` is the recorded run's decision and
    ``serve`` the rerun's. A path that forecast nothing in either run has 0 decisions compared."""
    if not input_digest(panel) == recorded.input_digest == again.input_digest:
        raise ParityRefused("input_digest_mismatch", "the outputs are from another panel")
    volumes = panel_dollar_volume(panel, recorded.sessions)
    reports = {}
    for path in RERUN_PATHS:
        first, second = getattr(recorded, path), getattr(again, path)
        if any(first.values()) or any(second.values()):
            reports[path] = flip_measure(first, second, volumes, config, limits)
        else:
            reports[path] = FlipReport(recorded.sessions, 0, ())
    return reports
