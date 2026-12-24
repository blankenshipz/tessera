"""Total returns from vendor rows, under the plan's ``data_contract.replay_policy``.

The arithmetic is ``tessera_trading_historicaldata.returns``; this module chooses which rows go
in. Without that package every function here refuses with ``returns_package_absent``: a second
copy of the split and dividend rules could drift from the audited one.

===================== ============================== =========================
Policy                Split, dividend, type          Volume
===================== ============================== =========================
``strict_settled``    settled rows                   settled rows
``provisional_events``  ``.provisional`` rows        settled rows
``provisional_all``   ``.provisional`` rows          ``.provisional`` rows
===================== ============================== =========================

Under ``strict_settled`` an event row is not knowable until up to 90 days after its ex-date, so a
replay sees the raw price fall with no split. That is what the policy means and the value is
still returned, but ``events_settled`` is then false: it is not a total return yet.

Under every policy the manifest's ``correction.*`` rows known at the view's time apply on top of
the event cells, exactly as the corporate-action audit applies them (``corrections.py``).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from ._common import PanelRefused
from .corrections import PROVISIONAL, vendor_module
from .panel import SessionView, check_policy

EVENT_SETTLE = timedelta(days=90)  # the vendor's correction window for split and dividend rows
RAW_PRICES = ("open", "high", "low", "close")


@dataclass(frozen=True)
class ReplayFields:
    """The row fields one policy reads."""

    split: str
    dividend: str
    dividend_type: str
    volume: str


def replay_fields(policy: str) -> ReplayFields:
    check_policy(policy)
    event = "" if policy == "strict_settled" else PROVISIONAL
    volume = PROVISIONAL if policy == "provisional_all" else ""
    return ReplayFields(
        f"split{event}", f"dividend{event}", f"dividend_type{event}", f"volume{volume}"
    )


def _vendor(name: str) -> Callable[..., float]:
    return getattr(vendor_module("returns"), name)


def _delegate(name: str, *arguments: Any, **options: Any) -> float:
    function = _vendor(name)
    try:
        return function(*arguments, **options)
    except ValueError as error:  # the vendor package's ReturnRefused, which carries a code
        code = getattr(error, "code", None)
        if code is None:
            raise
        raise PanelRefused(code, str(error).removeprefix(f"{code}: ")) from None


@dataclass(frozen=True)
class Events:
    """The split, dividend and dividend type with one ex-date (``None``: no such row)."""

    split: str | None = None
    dividend: float | None = None
    dividend_type: str | None = None


def total_return(before: float, after: float, events: Events | None = None) -> float:
    """The vendor package's ``total_return`` from ``before`` to ``after`` across ``events``."""
    found = events or Events()
    return _delegate(
        "total_return", before, after, found.split, found.dividend, found.dividend_type
    )


def span_total_return(
    before: float, after: float, events: Events, carried: Iterable[Events] = ()
) -> float:
    """The vendor package's ``span_total_return``: ``events`` are the end day's own and ``carried``
    those of the days without a price before it, oldest first. Without ``carried`` it is
    :func:`total_return`."""
    return _delegate(
        "span_total_return",
        before,
        after,
        events.split,
        events.dividend,
        events.dividend_type,
        carried=tuple(carried),
    )


def split_multiplier(split: str | None) -> float:
    """New shares per old share, from the vendor package."""
    return _delegate("split_multiplier", split)


def _stored_events(view: SessionView, entity: str, session: str) -> Events:
    fields = replay_fields(view.replay_policy)
    return Events(
        split=view.text(entity, fields.split, session) or None,
        dividend=view.number(entity, fields.dividend, session),
        dividend_type=view.text(entity, fields.dividend_type, session) or None,
    )


def events_on(view: SessionView, entity: str, session: str) -> Events:
    """The events in force on ``session``: the stored cells after the manifest corrections known
    at the view's time. A correction that cannot be applied safely is refused with the audit's own
    reason (``correction_ambiguous``, ``correction_unmapped``, ``correction_malformed``)."""
    stored = _stored_events(view, entity, session)
    day = view.corrected.get((entity, session))
    if day is None:
        return stored
    if day.event_problem:
        raise PanelRefused(
            day.event_problem, f"{entity} {session}: a manifest correction cannot be applied"
        )
    return Events(day.split or None, day.dividend, day.dividend_type or None)


def events_settled(view: SessionView, entity: str, session: str) -> bool:
    """False when ``strict_settled`` cannot yet tell "no event" from "not settled yet". A
    correction alone does not settle a day: its other cells may still be missing."""
    if view.replay_policy != "strict_settled" or _stored_events(view, entity, session) != Events():
        return True
    closed = view.stamps[view.index(session)].decision_time
    return closed + EVENT_SETTLE <= view.decision_time


@dataclass(frozen=True)
class SessionReturn:
    """The total return into ``session`` from the entity's previous priced session."""

    entity: str
    session: str
    previous_session: str
    value: float
    events_settled: bool
    adjacent: bool  # false when it spans a halt


def session_return(
    view: SessionView, entity: str, session: str | None = None, *, price_field: str = "close"
) -> SessionReturn | None:
    """The total return into ``session`` (default: the view's own), or ``None`` when the entity
    has no price on it or none before it.

    Only raw prices are read: an ``adj_*`` field is refused, because it is rewritten by every
    later corporate action. After a halt the return spans it and compounds any split dated
    inside it; a dividend dated inside it is refused, since its share basis is not recorded."""
    if price_field not in RAW_PRICES:
        raise PanelRefused(
            "adjusted_price_refused", f"{price_field!r} is not a raw price ({RAW_PRICES})"
        )
    session = view.session if session is None else session
    index = view.index(session)
    after = view.number(entity, price_field, session)
    if after is None:
        return None
    for earlier in range(index - 1, -1, -1):
        before = view.number(entity, price_field, view.stamps[earlier].session)
        if before is not None:
            break
    else:
        return None
    crossed = [stamp.session for stamp in view.stamps[earlier + 1 : index + 1]]
    splits = []
    for day in crossed:
        events = events_on(view, entity, day)
        if events.split:
            splits.append(events.split)
        if day != session and (events.dividend, events.dividend_type) != (None, None):
            raise PanelRefused(
                "dividend_inside_halt", f"{entity} has a dividend on {day}, a session with no price"
            )
    joined = Events("+".join(splits) or None, events.dividend, events.dividend_type)
    return SessionReturn(
        entity=entity,
        session=session,
        previous_session=view.stamps[earlier].session,
        value=total_return(before, after, joined),
        events_settled=all(events_settled(view, entity, day) for day in crossed),
        adjacent=earlier == index - 1,
    )
