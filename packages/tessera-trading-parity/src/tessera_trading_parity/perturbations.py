"""The seven R1 perturbations: changes to a run's input or form that must not move a forecast.

Three change the data, using what the synthetic generator planted. The panels before and after
then hold the same rows up to some instant, and every forecast decided before it must be equal:

* ``late_corporate_action``: a split's and a dividend's rows become known sessions later;
* ``universe_change``: the names planted to enter and to leave the universe do not;
* ``halt``: the planted halt does not happen. The halted run is also repeated.

Four change only how the same data is presented, so every forecast must be equal:

* ``padding``: filler names, retracted rows, an unread field, and empty sessions at both ends;
* ``shard_boundary``: serving in shards, each with a new model, handing over only the state;
* ``batch_size``: training in chunks. A chunk sees the history before it, since the training
  path carries no state, and only its new sessions' forecasts are kept;
* ``batch_order``: ``chunk.panel.rows``, the sessions of ``chunk.rows()`` and each session's rows
  are given in other orders. ``chunk.sessions`` and the order of serving are not: calendar order
  is their contract.

A result keeps two questions apart. ``comparisons`` are unperturbed against perturbed;
``parity`` is training against serving on the perturbed input. "Identical" is bit for bit.
Each comparison also counts the rank-buffer decisions that differ between its two sides, since a
difference far below any tolerance can still reverse a ranking.
"""

from __future__ import annotations

import copy
import random
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, fields, replace
from datetime import date, timedelta
from functools import cached_property
from typing import Any

from tessera_trading_book import BookLimits, PlannerConfig
from tessera_trading_panel import (
    Panel,
    PitRow,
    SessionStamp,
    build_batch,
    build_single_date,
)

from .flips import SessionVolumes, flip_measure, panel_dollar_volume
from .harness import (
    Chunk,
    FeatureRows,
    ForecastPaths,
    PathOutputs,
    ServingDay,
    SessionForecasts,
    _check_forecast,
    _pairs,
    input_digest,
    max_abs_difference,
    run_paths,
)
from .spec import ParityRefused, canonical_bytes

CHECKED, NOT_APPLICABLE = "checked", "not_applicable"
LATE_SESSIONS = 5
PAD_SESSIONS = 3  # at each end
SHARD_SIZES = (7, 30)
BATCH_SIZES = (16, 33)
ORDERS = ("reversed", "shuffled")
ORDER_SEED = 24
DEFAULT_PLANNER = PlannerConfig(cost_bps_per_side=5.0)
_ACTIONS = ("split", "dividend", "dividend_type")
_VOLUMES = ("volume", "volume.provisional")
_BAR = ("open", "high", "low", "close", *_VOLUMES)

ModelFactory = Callable[[], ForecastPaths]


@dataclass(frozen=True)
class Comparison:
    """``pairs`` counts the (session, entity) pairs that either side forecast. A pair only one
    side forecast makes ``max_abs_difference`` infinite. ``flips`` counts the differing
    entry/retain/exit decisions, each side planned from an empty book, out of
    ``decisions_compared``."""

    label: str
    pairs: int
    max_abs_difference: float
    identical: bool
    flips: int
    decisions_compared: int


@dataclass(frozen=True)
class PerturbationResult:
    """The figures are None when the perturbation is ``not_applicable``; ``reason`` says why."""

    name: str
    status: str
    reason: str | None = None
    comparisons: tuple[Comparison, ...] = ()
    parity: tuple[Comparison, ...] = ()
    detail: Mapping[str, Any] = field(default_factory=dict)

    @property
    def max_abs_difference(self) -> float | None:
        return max((c.max_abs_difference for c in self.comparisons), default=None)

    @property
    def identical(self) -> bool | None:
        return all(c.identical for c in self.comparisons) if self.comparisons else None

    @property
    def parity_max_abs_difference(self) -> float | None:
        return max((c.max_abs_difference for c in self.parity), default=None)

    @property
    def parity_identical(self) -> bool | None:
        return all(c.identical for c in self.parity) if self.parity else None


def perturbation_flips(result: PerturbationResult) -> int | None:
    """The flips over a result's ``comparisons`` and ``parity``; None if it was not checked."""
    if result.status != CHECKED:
        return None
    return sum(c.flips for c in (*result.comparisons, *result.parity))


@dataclass(frozen=True)
class PerturbationReport:
    input_digest: str
    results: tuple[PerturbationResult, ...]

    def result(self, name: str) -> PerturbationResult:
        return next(result for result in self.results if result.name == _known(name))

    @property
    def all_identical(self) -> bool:
        """Every perturbation was checked, moved nothing, and kept training equal to serving."""
        return all(result.identical and result.parity_identical for result in self.results)


def perturbation_flip_total(report: PerturbationReport) -> int:
    """The flips over every checked perturbation. One that was not checked adds none, so a total
    of 0 is a pass only when every status is ``checked``."""
    return sum(perturbation_flips(result) or 0 for result in report.results)


class _NotApplicable(Exception):  # noqa: N818 - becomes a status, not an error
    pass


@dataclass(frozen=True)
class _Run:
    """One model on one panel, with the unperturbed results computed once."""

    factory: ModelFactory
    panel: Panel
    planner: PlannerConfig = DEFAULT_PLANNER
    limits: BookLimits | None = None

    @cached_property
    def outputs(self) -> PathOutputs:
        return run_paths(self.factory(), self.panel)

    @cached_property
    def rows(self) -> dict[str, FeatureRows]:
        return build_batch(self.panel)

    @cached_property
    def volumes(self) -> SessionVolumes:
        return panel_dollar_volume(self.panel, self.panel.sessions)

    def on(self, panel: Panel) -> PathOutputs:
        return run_paths(self.factory(), panel)

    def event(self, kind: str) -> dict[str, Any]:
        """The first planted event of ``kind``."""
        events = [e for e in (self.panel.truth or {}).get("events", ()) if e["kind"] == kind]
        if not events:
            raise _NotApplicable(f"the panel has no planted {kind}")
        return min(events, key=lambda e: (e.get("session", ""), e["entity"]))

    def rows_changed(self, panel: Panel) -> int:
        """How many feature rows differ on ``panel``. With none, the model saw no perturbation."""
        after = build_batch(panel)
        changed = 0
        for session, rows in self.rows.items():
            old, new = ({row["entity"]: row for row in side} for side in (rows, after[session]))
            changed += sum(old.get(name) != new.get(name) for name in old.keys() | new.keys())
        if not changed:
            raise _NotApplicable("the perturbed panel gives the same feature rows")
        return changed

    def compare(
        self,
        label: str,
        left: SessionForecasts,
        right: SessionForecasts,
        sessions: Iterable[str],
        volumes: SessionVolumes,
    ) -> Comparison:
        """Both sides are planned with the same ``volumes``, so only forecasts can cause a flip."""
        a, b = ({name: side[name] for name in sessions} for side in (left, right))
        difference = max_abs_difference(a, b)
        flips = flip_measure(a, b, volumes, self.planner, self.limits)
        return Comparison(
            label,
            len(_pairs(a) | _pairs(b)),
            difference,
            canonical_bytes(a) == canonical_bytes(b),
            flips.count,
            flips.compared,
        )

    def both(
        self,
        label: str,
        before: PathOutputs,
        after: PathOutputs,
        sessions: tuple[str, ...],
        volumes: SessionVolumes,
    ) -> list[Comparison]:
        return [
            self.compare(f"{label}: train", before.train, after.train, sessions, volumes),
            self.compare(f"{label}: serve", before.serve, after.serve, sessions, volumes),
        ]

    def parity(self, label: str, outputs: PathOutputs, volumes: SessionVolumes) -> Comparison:
        return self.compare(
            f"{label}: train vs serve", outputs.train, outputs.serve, outputs.sessions, volumes
        )


def _with(panel: Panel, rows: Iterable[PitRow], **changes: Any) -> Panel:
    """``panel`` with other rows. The planted truth no longer describes it and is dropped."""
    return replace(panel, rows=tuple(rows), truth=None, **changes)


def _decided_before_change(before: Panel, after: Panel) -> tuple[str, ...]:
    """The sessions whose decision time precedes the first row that only one panel holds."""
    differing = set(before.rows) ^ set(after.rows)
    if not differing:
        raise _NotApplicable("the perturbation changes no row")
    first = min(row.known for row in differing)
    sessions = tuple(s.session for s in before.stamps if s.decision_time < first)
    if not sessions:
        raise _NotApplicable("no session is decided before the perturbation")
    return sessions


def _day(session: str) -> str:
    return f"{session}T00:00:00Z"


def _late_corporate_action(run: _Run) -> PerturbationResult:
    """Each late panel is compared with the original up to the ex-date, and with one that never
    has the action up to its arrival. The second also covers the sessions in between."""
    panel = run.panel
    comparisons, parity, detail = [], [], {}
    for kind in ("split", "dividend"):
        event = run.event(kind)
        at = panel.index(event["session"])
        if at + LATE_SESSIONS >= len(panel.stamps):
            raise _NotApplicable(f"the planted {kind} is too close to the last session")
        arrival = panel.stamps[at + LATE_SESSIONS]
        delay = arrival.decision_time - panel.stamps[at].decision_time
        action = [
            row
            for row in panel.rows
            if row.entity == event["entity"]
            and row.event_time == _day(event["session"])
            and row.field.removesuffix(".provisional") in _ACTIONS
        ]
        moved = set(action)
        others = [row for row in panel.rows if row not in moved]
        delayed = [
            replace(row, known_at=min(row.known + delay, panel.as_of).isoformat()) for row in action
        ]
        never, late = _with(panel, others), _with(panel, [*others, *delayed])
        changed = run.rows_changed(late)
        outputs, volumes = run.on(late), panel_dollar_volume(late, late.sessions)
        for label, other, before in (
            ("on time", panel, run.outputs),
            ("never", never, run.on(never)),
        ):
            decided = _decided_before_change(other, late)
            comparisons += run.both(f"{kind} {label} vs late", before, outputs, decided, volumes)
        parity.append(run.parity(f"late {kind}", outputs, volumes))
        detail[kind] = {
            "entity": event["entity"],
            "session": event["session"],
            "arrival_session": arrival.session,
            "feature_rows_changed": changed,
        }
    return _checked("late_corporate_action", comparisons, parity, detail)


def _universe_change(run: _Run) -> PerturbationResult:
    """From the planted change on, the name's volume is held at its level of the day before."""
    panel = run.panel
    comparisons, parity, detail = [], [run.parity("planted", run.outputs, run.volumes)], {}
    for kind in ("enters_universe", "leaves_universe"):
        event = run.event(kind)
        entity, start = event["entity"], _day(event["volume_changes_on"])
        held: dict[str, Any] = {}
        rows = []
        for row in sorted(panel.rows, key=lambda row: (row.event_time, row.order)):
            if row.entity == entity and row.field in _VOLUMES:
                if row.event_time < start:
                    held[row.field] = row.value
                elif row.field in held:
                    row = replace(row, value=held[row.field])
            rows.append(row)
        after = _with(panel, rows)
        volumes = panel_dollar_volume(after, after.sessions)
        flipped = [
            s for s in panel.sessions if (entity in run.volumes[s]) != (entity in volumes[s])
        ]
        if not flipped:
            raise _NotApplicable(f"{entity} has the same membership either way")
        outputs = run.on(after)
        decided = _decided_before_change(panel, after)
        comparisons += run.both(f"{kind} vs not", run.outputs, outputs, decided, volumes)
        parity.append(run.parity(f"without {kind}", outputs, volumes))
        detail[kind] = {
            "entity": entity,
            "volume_changes_on": event["volume_changes_on"],
            "first_membership_change": flipped[0],
            "sessions_with_other_membership": len(flipped),
        }
    return _checked("universe_change", comparisons, parity, detail)


def _halt(run: _Run) -> PerturbationResult:
    """The panel without the halt repeats the name's last bar on the halted sessions."""
    panel = run.panel
    event = run.event("halt")
    entity, halted = event["entity"], event["sessions"]
    start = panel.index(halted[0])
    if start == 0:
        raise _NotApplicable("the planted halt starts at the first session: no earlier bar")
    before = panel.stamps[start - 1]
    last_bar = [
        row for row in panel.rows if row.entity == entity and row.event_time == _day(before.session)
    ]
    filled = [
        replace(
            row,
            event_time=_day(day),
            known_at=min(
                row.known + (panel.decision_time(day) - before.decision_time), panel.as_of
            ).isoformat(),
        )
        for day in halted
        for row in last_bar
    ]
    trading = _with(panel, [*panel.rows, *filled])
    changed = run.rows_changed(trading)
    outputs, volumes = run.on(trading), panel_dollar_volume(trading, trading.sessions)
    decided = _decided_before_change(panel, trading)
    comparisons = run.both("halted vs trading", run.outputs, outputs, decided, volumes)
    comparisons += run.both(
        "halted, repeated", run.outputs, run.on(panel), panel.sessions, run.volumes
    )
    detail = {
        "entity": entity,
        "sessions": list(halted),
        "feature_rows_changed": changed,
        "forecasts_while_halted": sum(
            entity in path[day] for path in (run.outputs.train, run.outputs.serve) for day in halted
        ),
    }
    parity = [
        run.parity("halted", run.outputs, run.volumes),
        run.parity("trading", outputs, volumes),
    ]
    return _checked("halt", comparisons, parity, detail)


def _padding(run: _Run) -> PerturbationResult:
    panel = run.panel
    first, last = panel.stamps[0], panel.stamps[-1]

    def shifted(stamp: SessionStamp, days: int) -> SessionStamp:
        day = date.fromisoformat(stamp.session) + timedelta(days=days)
        return SessionStamp(day.isoformat(), stamp.decision_time + timedelta(days=days))

    lead = [shifted(first, -n) for n in range(PAD_SESSIONS, 0, -1)]
    trail = [shifted(last, n) for n in range(1, PAD_SESSIONS + 1)]
    stamps = (*lead, *panel.stamps, *trail)

    def filler(entity: str, name: str, stamp: SessionStamp, **more: Any) -> PitRow:
        known = stamp.decision_time.isoformat()
        return PitRow(entity, name, _day(stamp.session), known, dimension="1d", **more)

    priced = {(row.entity, row.event_time) for row in panel.rows if row.field == "close"}
    names = sorted({entity for entity, _ in priced})
    # A null close would count as a printed price in the universe rule, so a real name's missing
    # sessions are padded with retracted rows and nulls go to names that never trade.
    empty = [
        filler(f"padding:{n}", name, stamp) for n in range(2) for stamp in stamps for name in _BAR
    ]
    retracted = [
        filler(entity, name, stamp, retracted=True)
        for entity in names
        for stamp in stamps
        if (entity, _day(stamp.session)) not in priced
        for name in ("open", "high", "low", "close")
    ]
    unread = [filler(entity, "padding", stamp) for entity in names for stamp in panel.stamps]
    padded = _with(
        panel,
        [*panel.rows, *empty, *retracted, *unread],
        stamps=stamps,
        as_of=max(panel.as_of, stamps[-1].decision_time),
    )
    outputs, volumes = run.on(padded), panel_dollar_volume(padded, padded.sessions)
    blank: dict[str, dict[str, float]] = {stamp.session: {} for stamp in (*lead, *trail)}
    unpadded = replace(
        outputs,
        train={**blank, **run.outputs.train},
        serve={**blank, **run.outputs.serve},
    )
    comparisons = run.both("padded", unpadded, outputs, outputs.sessions, volumes)
    detail = {
        "null_rows": len(empty),
        "retracted_rows": len(retracted),
        "unread_rows": len(unread),
        "empty_sessions": len(blank),
    }
    return _checked("padding", comparisons, [run.parity("padded", outputs, volumes)], detail)


def _pieces(sessions: tuple[str, ...], sizes: tuple[int, ...]) -> dict[int, list[tuple[str, ...]]]:
    """The sessions cut into runs of each size that cuts them at all."""
    found = {
        size: [sessions[at : at + size] for at in range(0, len(sessions), size)]
        for size in sizes
        if size < len(sessions)
    }
    if not found:
        raise _NotApplicable(f"needs more than {min(sizes)} sessions")
    return found


def _shard_boundary(run: _Run) -> PerturbationResult:
    """Each shard reads a panel cut at its own end, as a separate serving job would."""
    comparisons, parity, detail = [], [], {}
    sessions = run.panel.sessions
    for size, shards in _pieces(sessions, SHARD_SIZES).items():
        served: dict[str, dict[str, float]] = {}
        state = run.factory().initial_state()
        for shard in shards:
            model, state = run.factory(), copy.deepcopy(state)
            cut = run.panel.truncated(shard[-1])
            for name in shard:
                day = ServingDay(name, build_single_date(cut, name))
                forecast, state = model.serve_path(state, day)
                served[name] = _check_forecast(forecast, f"serve {name}")
        label = f"shards of {size}"
        comparisons.append(
            run.compare(f"{label}: serve", run.outputs.serve, served, sessions, run.volumes)
        )
        parity.append(
            run.compare(
                f"{label}: train vs serve", run.outputs.train, served, sessions, run.volumes
            )
        )
        detail[label] = {"shards": len(shards)}
    return _checked("shard_boundary", comparisons, parity, detail)


def _train(model: ForecastPaths, chunk: Chunk) -> dict[str, dict[str, float]]:
    found = model.train_path(chunk)
    if not isinstance(found, Mapping) or set(found) != set(chunk.sessions):
        raise ParityRefused(
            "forecast_sessions_mismatch", "train_path must return exactly the chunk's sessions"
        )
    return {name: _check_forecast(found[name], f"train {name}") for name in chunk.sessions}


def _batch_size(run: _Run) -> PerturbationResult:
    comparisons, parity, detail = [], [], {}
    sessions = run.panel.sessions
    for size, batches in _pieces(sessions, BATCH_SIZES).items():
        trained: dict[str, dict[str, float]] = {}
        for batch in batches:
            history = sessions[: run.panel.index(batch[-1]) + 1]
            found = _train(run.factory(), Chunk.of(run.panel, history))
            trained.update((name, found[name]) for name in batch)
        label = f"batches of {size}"
        comparisons.append(
            run.compare(f"{label}: train", run.outputs.train, trained, sessions, run.volumes)
        )
        parity.append(
            run.compare(
                f"{label}: train vs serve", trained, run.outputs.serve, sessions, run.volumes
            )
        )
        detail[label] = {"batches": len(batches)}
    return _checked("batch_size", comparisons, parity, detail)


def _arranged(items: Iterable[Any], order: str, key: str) -> list[Any]:
    out = list(items)
    if order == "reversed":
        out.reverse()
    else:
        random.Random(f"{ORDER_SEED}|{key}").shuffle(out)
    return out


@dataclass
class _Reads:
    """What the training path took in another order: ``sessions`` whose rows ``chunk.rows()``
    gave reordered, and whether the model itself read ``chunk.panel.rows``."""

    sessions: int = 0
    panel_rows: bool = False


@dataclass(frozen=True)
class _ReorderedPanel(Panel):
    """The same releases with ``rows`` out of order, also in panels derived from this one."""

    order: str = ORDERS[0]
    reads: _Reads = field(default_factory=_Reads, compare=False)

    def __post_init__(self) -> None:
        super().__post_init__()
        object.__setattr__(self, "rows", tuple(_arranged(self.rows, self.order, "panel")))

    @property
    def rows(self) -> tuple[PitRow, ...]:
        # The panel package's own reads do not count: its builders put the rows back in order.
        reader = sys._getframe(1).f_globals.get("__name__", "")
        builder = reader.partition(".")[0] == "tessera_trading_panel"
        if not builder and reader not in ("dataclasses", __name__):
            self.reads.panel_rows = True
        return self.__dict__["rows"]

    @rows.setter
    def rows(self, value: Iterable[PitRow]) -> None:
        self.__dict__["rows"] = value


def _reordered(panel: Panel, order: str) -> _ReorderedPanel:
    out = _ReorderedPanel(**{f.name: getattr(panel, f.name) for f in fields(Panel)}, order=order)
    if out.rows == panel.rows:
        raise _NotApplicable("the panel's rows have no other order")
    return out


@dataclass(frozen=True)
class _ReorderedChunk(Chunk):
    """``rows()`` gives the same rows with the sessions, and each session's rows, reordered."""

    panel: _ReorderedPanel

    def rows(self) -> dict[str, FeatureRows]:
        order, found = self.panel.order, super().rows()
        given = {
            session: _arranged(rows, order, session)
            for session, rows in _arranged(found.items(), order, "sessions")
        }
        self.panel.reads.sessions = sum(given[session] != found[session] for session in found)
        return given


def _batch_order(run: _Run) -> PerturbationResult:
    """Not applicable unless both paths took something in another order. A training path that
    reads ``chunk.panel`` only through the panel package's builders did not: they sort."""
    comparisons, parity, detail = [], [], {}
    panel, sessions = run.panel, run.panel.sessions
    cut = Chunk.of(panel)
    for order in ORDERS:
        chunk = _ReorderedChunk(_reordered(cut.panel, order), cut.sessions)
        trained = _train(run.factory(), chunk)
        reads = chunk.panel.reads
        # A forecast that moved is proof enough that the order reached the model.
        if not (reads.sessions or reads.panel_rows) and trained == run.outputs.train:
            raise _NotApplicable(
                "the training path read neither chunk.rows() nor chunk.panel.rows, "
                "so its input kept its order"
            )
        model = run.factory()
        state = model.initial_state()
        served, moved = {}, 0
        for name in sessions:
            rows = build_single_date(panel, name)
            given = _arranged(rows, order, name)
            moved += given != rows
            forecast, state = model.serve_path(state, ServingDay(name, given))
            served[name] = _check_forecast(forecast, f"serve {name}")
        if not moved:
            raise _NotApplicable("no session has two rows to reorder")
        outputs = PathOutputs(run.outputs.input_digest, sessions, trained, served)
        comparisons += run.both(order, run.outputs, outputs, sessions, run.volumes)
        parity.append(run.parity(order, outputs, run.volumes))
        detail[order] = {
            "train_sessions_reordered": reads.sessions,
            "train_read_reordered_panel_rows": reads.panel_rows,
            "serve_sessions_reordered": moved,
        }
    return _checked("batch_order", comparisons, parity, detail)


def _checked(
    name: str,
    comparisons: Iterable[Comparison],
    parity: Iterable[Comparison],
    detail: Mapping[str, Any],
) -> PerturbationResult:
    return PerturbationResult(name, CHECKED, None, tuple(comparisons), tuple(parity), detail)


_CHECKS: dict[str, Callable[[_Run], PerturbationResult]] = {
    "late_corporate_action": _late_corporate_action,
    "universe_change": _universe_change,
    "halt": _halt,
    "padding": _padding,
    "shard_boundary": _shard_boundary,
    "batch_size": _batch_size,
    "batch_order": _batch_order,
}
PERTURBATIONS = tuple(_CHECKS)


def _known(name: str) -> str:
    if name not in PERTURBATIONS:
        raise ParityRefused(
            "perturbation_unknown", f"{name!r} is not one of {', '.join(PERTURBATIONS)}"
        )
    return name


def _perturb(name: str, run: _Run) -> PerturbationResult:
    try:
        return _CHECKS[_known(name)](run)
    except _NotApplicable as reason:
        return PerturbationResult(name, NOT_APPLICABLE, str(reason))


def run_perturbation(
    name: str,
    model_factory: ModelFactory,
    panel: Panel,
    *,
    planner: PlannerConfig = DEFAULT_PLANNER,
    limits: BookLimits | None = None,
) -> PerturbationResult:
    """Run one of :data:`PERTURBATIONS`. ``model_factory`` must give an equal model each time.

    A panel without the planted event a perturbation needs makes it ``not_applicable``.
    ``planner`` and ``limits`` make the decisions whose flips are counted."""
    return _perturb(name, _Run(model_factory, panel, planner, limits))


def run_all_perturbations(
    model_factory: ModelFactory,
    panel: Panel,
    *,
    planner: PlannerConfig = DEFAULT_PLANNER,
    limits: BookLimits | None = None,
) -> PerturbationReport:
    """Run all seven, in order, against one unperturbed run."""
    run = _Run(model_factory, panel, planner, limits)
    return PerturbationReport(
        input_digest(panel), tuple(_perturb(name, run) for name in PERTURBATIONS)
    )
