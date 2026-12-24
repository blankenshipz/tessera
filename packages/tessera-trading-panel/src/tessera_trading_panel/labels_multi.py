"""The beta-residual label over a horizon of ``h`` sessions, and its non-overlapping streams.

This is the label of :mod:`.labels` held longer. For a decision at session *t* the window runs
from the next open to the open ``h`` sessions after it, ``open(t+1) -> open(t+1+h)``: for five
sessions, ``open(t+1) -> open(t+6)``. The label is still ``total_return - beta * benchmark_return``
with *t*'s own universe, *t*'s weights and the beta fitted up to *t*. Horizon 1 is computed by
:func:`.labels.build_labels` itself, so its values and JSON are the one-session label's.

**Compounding.** The holding is followed from open to open through every session in the window on
which the name has an open. Each step is one vendor return with the events whose ex-date is the
step's last session, and the steps multiply. So the ex-dates *t+2* to *t+1+h* count, the entry
session's does not, and a dividend is reinvested at the open of its ex-date. A step across a halt is
the vendor's ``span_total_return``, with the events of the sessions without an open carried in date
order: splits dated inside the halt compound, and a dividend on the session the name resumes is
paid on the share count after them. A dividend dated inside the halt is refused
(``dividend_inside_halt``).

**Delisting.** A name whose last session lies in *t+1* to *t+h* has no exit open. Its return runs to
its last close and is compounded with the caller's ``FinalReturn`` for that session; an event dated
after the last session is not read. Without a final return the name is excluded and listed
(``exit_price_missing``). So is a name that is only halted at the exit: at the snapshot the two look
the same. A final return for another session than the last one with a price, or for a name with an
exit open, is refused (``final_return_mismatch``). One dated at or after the exit session is not
this window's concern and is ignored.

**Maturity.** Prices are read as known at the decision time of the exit session, *t+1+h*. Until the
panel holds that session the label is refused (``label_window_open``). Under ``strict_settled``
events are read 90 days later and the label is available only then. The exit is the window's latest
ex-date, so every earlier one has settled by that time too.

**Streams.** Labels of neighbouring decision sessions share most of their window, so they are not
independent observations. :func:`split_streams` deals them into ``h`` streams by the session's
index in the panel modulo ``h``. Within a stream decisions are at least ``h`` sessions apart: one
window ends at ``open(t+1+h)``, where the next may begin, so no two overlap. Stream numbers count
from the panel's first session. Appending sessions leaves them alone; starting the panel elsewhere
renumbers them.

**Freezing.** A label records the sessions it was computed from as the one-session label does, but
``labels.freeze_label``, ``labels.freeze_labels`` and ``labels.label_correction`` refuse a horizon
above 1 (``label_horizon_unsupported``): their rules are those of the one-session window.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields
from datetime import datetime
from typing import Any

from ._common import PanelRefused, digest, positive_int, utc_text
from .labels import (
    AuditReads,
    BetaRule,
    Exclusion,
    FinalReturn,
    Label,
    _audit_reads,
    _basket,
    _finals,
    build_labels,
    trailing_betas,
)
from .panel import Panel, SessionView
from .returns_view import EVENT_SETTLE, Events, events_on, span_total_return, total_return
from .universe import Universe, UniverseRule, rule_for, universe_at

MULTI_LABEL_VERSION = "tessera-trading-label-multi-v1"
DEFAULT_HORIZON = 5


@dataclass(frozen=True)
class MultiLabel:
    """One name's label over ``horizon`` sessions. The other fields are those of ``Label``."""

    horizon: int
    session: str
    entity: str
    entry_session: str
    exit_session: str
    replay_policy: str
    snapshot_at: datetime  # when prices were read
    available_at: datetime  # when every input was known: use the label from here on
    total_return: float
    benchmark_return: float
    benchmark_weight_covered: float  # share of the basket whose window return was known
    beta: float
    value: float
    audit_sessions: tuple[str, ...]  # t and the window's sessions on which the name had a price
    final_return: float | None = None
    final_return_basis: str | None = None
    data_label: str | None = None
    benchmark_reads: tuple[AuditReads, ...] = ()
    beta_reads: tuple[AuditReads, ...] = ()

    def to_json(self) -> dict[str, Any]:
        """At horizon 1, the one-session label's JSON; otherwise the same fields plus
        ``horizon``, under this module's own version."""
        out = Label(**{f.name: getattr(self, f.name) for f in fields(Label)}).to_json()
        if self.horizon != 1:
            out.update(version=MULTI_LABEL_VERSION, horizon=self.horizon)
        return out

    @property
    def digest(self) -> str:
        return digest(self.to_json())


@dataclass(frozen=True)
class MultiLabelSet:
    """Every universe member of ``session``, as a label or an exclusion."""

    session: str
    horizon: int
    labels: tuple[MultiLabel, ...]
    exclusions: tuple[Exclusion, ...]


# -- the window ----------------------------------------------------------------------------


@dataclass(frozen=True)
class _Held:
    """One member's return over the window, and the window's sessions it was read on."""

    value: float
    sessions: tuple[str, ...]
    final: FinalReturn | None


def _compound(steps: list[float]) -> float:
    """One step is returned as it is: ``1 + r - 1`` would round it."""
    return steps[0] if len(steps) == 1 else math.prod(1.0 + step for step in steps) - 1.0


def _hold(
    prices: SessionView,
    events: SessionView,
    entity: str,
    window: tuple[str, ...],
    final: FinalReturn | None,
) -> _Held:
    """The return from the open of ``window[0]`` to the open of ``window[-1]``, or to the final
    return of a name that ended in between."""
    entry, exit_ = window[0], window[-1]
    before = prices.number(entity, "open", entry)
    if before is None:
        raise PanelRefused("entry_price_missing", f"no open on {entry}")
    sold = prices.number(entity, "open", exit_)
    if final is not None and final.last_session > window[-2]:
        final = None  # it ended after the last session held: not this window's concern
    priced = tuple(
        day
        for day in window
        if any(prices.number(entity, field, day) is not None for field in ("open", "close"))
    )
    last = None  # the last close, of a name that ended
    if sold is not None:
        if final is not None:
            raise PanelRefused(
                "final_return_mismatch", f"it still traded after {final.last_session}"
            )
    elif final is None:
        raise PanelRefused(
            "exit_price_missing", f"no open on {exit_} and no final return: halted or delisted"
        )
    else:
        last = prices.number(entity, "close", priced[-1])
        if final.last_session != priced[-1] or last is None:
            raise PanelRefused(
                "final_return_mismatch",
                f"its last session with a price is {priced[-1]}, not {final.last_session}",
            )

    steps: list[float] = []
    carried: list[Events] = []  # of the sessions without an open since the last step
    for day in window[1 : window.index(priced[-1]) + 1]:
        found = events_on(events, entity, day)
        after = prices.number(entity, "open", day)
        if after is None and last is not None and day == priced[-1]:
            after = last  # it closed on its last session without an open
        if after is None:
            if (found.dividend, found.dividend_type) != (None, None):
                raise PanelRefused(
                    "dividend_inside_halt", f"{entity} has a dividend on {day}, without an open"
                )
            carried.append(found)
            continue
        steps.append(span_total_return(before, after, found, carried))
        before, carried = after, []
    if final is not None and last is not None:
        steps += [total_return(before, last), final.value]
    return _Held(_compound(steps), priced, final)


def _hold_all(
    prices: SessionView,
    events: SessionView,
    universe: Universe,
    window: tuple[str, ...],
    finals: Mapping[str, FinalReturn],
) -> dict[str, _Held | PanelRefused]:
    out: dict[str, _Held | PanelRefused] = {}
    for entity in universe.names:
        try:
            out[entity] = _hold(prices, events, entity, window, finals.get(entity))
        except PanelRefused as error:
            if error.code == "returns_package_absent":
                raise
            out[entity] = error
    return out


# -- building ------------------------------------------------------------------------------


def build_multi_labels(
    panel: Panel,
    session: str,
    horizon: int = DEFAULT_HORIZON,
    *,
    universe_rule: UniverseRule | None = None,
    beta_rule: BetaRule | None = None,
    final_returns: Iterable[FinalReturn] = (),
) -> MultiLabelSet:
    """Every universe member of ``session`` as a label over ``horizon`` sessions or an exclusion,
    sorted by entity.

    Refuses as ``build_labels`` does: ``label_window_open`` until the panel holds the exit session
    and ``label_events_unsettled`` when ``strict_settled`` events settle after the panel's cut. A
    horizon that is not a positive integer is ``parameter_invalid``."""
    if positive_int(horizon, "horizon") == 1:
        found = build_labels(
            panel,
            session,
            universe_rule=universe_rule,
            beta_rule=beta_rule,
            final_returns=final_returns,
        )
        labels = tuple(
            MultiLabel(horizon=1, **{f.name: getattr(label, f.name) for f in fields(Label)})
            for label in found.labels
        )
        return MultiLabelSet(session, 1, labels, found.exclusions)
    return _build(panel, session, horizon, universe_rule, beta_rule, final_returns)


def _build(
    panel: Panel,
    session: str,
    horizon: int,
    universe_rule: UniverseRule | None,
    beta_rule: BetaRule | None,
    final_returns: Iterable[FinalReturn],
) -> MultiLabelSet:
    index = panel.index(session)
    if index + 1 + horizon >= len(panel.stamps):
        raise PanelRefused(
            "label_window_open", f"the {horizon}-session window of {session} is not in the panel"
        )
    window = panel.sessions[index + 1 : index + 2 + horizon]
    entry, exit_ = window[0], window[-1]
    snapshot = panel.decision_time(exit_)
    available = snapshot
    if panel.replay_policy == "strict_settled":
        available = snapshot + EVENT_SETTLE
        if available > panel.as_of:
            raise PanelRefused(
                "label_events_unsettled",
                f"events on {exit_} settle at {utc_text(available)}, after the cut",
            )
    view = panel.view(session)
    universe = universe_at(view, rule_for(panel, universe_rule))
    if not universe.members:
        return MultiLabelSet(session, horizon, (), ())
    prices = panel.view(exit_)
    events = prices if available == snapshot else panel.view(exit_, available)
    outcomes = _hold_all(prices, events, universe, window, _finals(final_returns))
    held = {name: item for name, item in outcomes.items() if isinstance(item, _Held)}
    betas = trailing_betas(view, universe, beta_rule or BetaRule())
    benchmark_reads = _audit_reads({name: (session, *item.sessions) for name, item in held.items()})
    basket: tuple[float, float] | None = None  # computed for the first label: there may be none
    labels: list[MultiLabel] = []
    exclusions: list[Exclusion] = []
    for entity in sorted(universe.names):
        gained, beta = outcomes[entity], betas[entity]
        if isinstance(gained, PanelRefused):
            exclusions.append(Exclusion(session, entity, gained.code, gained.detail))
            continue
        if isinstance(beta, PanelRefused):
            exclusions.append(Exclusion(session, entity, beta.code, beta.detail))
            continue
        if basket is None:
            basket = _basket({name: item.value for name, item in held.items()}, universe)
        benchmark, covered = basket
        labels.append(
            MultiLabel(
                horizon=horizon,
                session=session,
                entity=entity,
                entry_session=entry,
                exit_session=exit_,
                replay_policy=panel.replay_policy,
                snapshot_at=snapshot,
                available_at=available,
                total_return=gained.value,
                benchmark_return=benchmark,
                benchmark_weight_covered=covered,
                beta=beta.value,
                value=gained.value - beta.value * benchmark,
                audit_sessions=(session, *gained.sessions),
                final_return=None if gained.final is None else gained.final.value,
                final_return_basis=None if gained.final is None else gained.final.basis,
                data_label=panel.label,
                benchmark_reads=benchmark_reads,
                beta_reads=beta.reads,
            )
        )
    return MultiLabelSet(session, horizon, tuple(labels), tuple(exclusions))


def build_multi_label_series(
    panel: Panel,
    sessions: Iterable[str],
    horizon: int = DEFAULT_HORIZON,
    *,
    universe_rule: UniverseRule | None = None,
    beta_rule: BetaRule | None = None,
    final_returns: Iterable[FinalReturn] = (),
) -> dict[str, MultiLabelSet]:
    """:func:`build_multi_labels` for each of ``sessions``, in calendar order. One session that
    cannot be labelled yet refuses the whole series, so none goes missing unnoticed."""
    wanted = sorted(sessions, key=panel.index)
    if len(set(wanted)) != len(wanted):
        raise PanelRefused("session_repeated", "a session is asked for twice")
    finals = tuple(final_returns)
    return {
        session: build_multi_labels(
            panel,
            session,
            horizon,
            universe_rule=universe_rule,
            beta_rule=beta_rule,
            final_returns=finals,
        )
        for session in wanted
    }


# -- streams -------------------------------------------------------------------------------


def stream_index(panel: Panel, session: str, horizon: int = DEFAULT_HORIZON) -> int:
    """The non-overlapping stream of ``session``: its index in the panel modulo ``horizon``."""
    return panel.index(session) % positive_int(horizon, "horizon")


def split_streams(
    labels: Iterable[MultiLabel | MultiLabelSet], panel: Panel, horizon: int = DEFAULT_HORIZON
) -> dict[int, tuple[MultiLabel, ...]]:
    """Every label under its stream, 0 to ``horizon - 1``, sorted by session and entity. Each
    label is in exactly one stream, and a stream with none is an empty tuple.

    Takes labels, or label sets such as ``build_multi_label_series(...).values()``; exclusions
    stay in the sets. A label of another horizon, or whose window is not ``horizon`` sessions of
    this panel, is refused (``horizon_mismatch``): its stream could overlap. So is a second label
    for one session and entity (``label_repeated``)."""
    streams: dict[int, list[MultiLabel]] = {
        number: [] for number in range(positive_int(horizon, "horizon"))
    }
    seen: set[tuple[str, str]] = set()
    for item in labels:
        for label in item.labels if isinstance(item, MultiLabelSet) else (item,):
            span = panel.index(label.exit_session) - panel.index(label.session)
            if label.horizon != horizon or span != horizon + 1:
                raise PanelRefused(
                    "horizon_mismatch",
                    f"{label.entity} {label.session} is not a {horizon}-session label here",
                )
            if (label.session, label.entity) in seen:
                raise PanelRefused(
                    "label_repeated", f"{label.entity} {label.session} is given twice"
                )
            seen.add((label.session, label.entity))
            streams[stream_index(panel, label.session, horizon)].append(label)
    return {
        number: tuple(sorted(found, key=lambda label: (label.session, label.entity)))
        for number, found in streams.items()
    }
