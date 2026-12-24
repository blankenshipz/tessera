"""The adjusted open tape the book trades on, and the trailing dollar volume it is weighted by.

**Tape.** A total-return index of raw opens, for one entity over its sessions with an open::

    tape[first] = 1.0
    tape[p] = tape[q] * (1 + span_total_return(open[q], open[p], *events[p], carried=...))

where *q* is the previous session with an open. An event with ex-date *p* takes effect between
close(p-1) and open(p), so it belongs to the step into open(p). Events come from
``price_days`` (vendor corrections applied) and ``priced_pairs`` of
``tessera-trading-historicaldata``; the latter carries an event dated on a day without an open
into the next step. ``priced_pairs`` pairs by close; it is given the opens in that place, so a day
with a close and no open is unpriced here.

Every entity starts at 1.0, whatever its price was. Only ratios within one entity mean anything;
a tape value is not a price in dollars. The index runs forward, so a later corporate action
never changes an earlier value, unlike the vendor's ``adj_*`` fields.

**What it knows.** The tape is the realized outcome, so it uses everything known at the panel's
``as_of``, with event fields chosen by the panel's replay policy as the panel's labels do. It must
not be a feature. Under ``strict_settled`` an event reaches the rows up to 90 days late, so steps
after ``settled_through`` may still miss one.

**Dollar volume** is an input to decisions, so each session's value uses only what was known at
that session's decision time. It is the panel's universe measure itself, not a second copy.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace

from tessera_trading_historicaldata.integrity import (
    CA_SPIN_VALUE_OMITTED,
    PriceDay,
    PricedPair,
    price_days,
    priced_pairs,
)
from tessera_trading_historicaldata.returns import ReturnRefused, has_spin, span_total_return
from tessera_trading_panel import Panel, UniverseRule, as_of_view
from tessera_trading_panel.pit import DAILY, AsOfView, PitRow
from tessera_trading_panel.returns_view import EVENT_SETTLE, replay_fields
from tessera_trading_panel.universe import trailing_dollar_volume

from .errors import NON_SESSION_ROW, StrategyError

UNUSABLE_CORPORATE_ACTION = "unusable_corporate_action"

TAPE_START = 1.0
_EVENT_FIELDS = ("split", "dividend", "dividend_type")


@dataclass(frozen=True)
class TapeIssue:
    """A step into ``session`` whose return is not the true one. ``code`` is the
    historical-data package's reason.

    ``bridged`` steps have no computable return and were held flat. The others are
    ``ca_spin_value_omitted``: the return is computed, without the distributed shares' value."""

    entity: str
    session: str
    code: str
    bridged: bool


@dataclass(frozen=True)
class OpenTape:
    """``opens`` is ``run_book``'s ``open_tape``: entity -> session -> adjusted open.

    ``settled_through`` is the last session up to which every event is known, or None when
    there is none."""

    opens: dict[str, dict[str, float]]
    issues: tuple[TapeIssue, ...]
    settled_through: str | None


def build_open_tape(panel: Panel, *, bridge_unusable: bool = False) -> OpenTape:
    """The tape of every entity in ``panel`` with a daily open.

    ``panel`` may hold the vendor's ``correction.*`` rows, the revisions ``apply_corrections``
    makes of them, or both: the result is the same. An open on a day that is not one of the
    panel's sessions is refused (``non_session_row``).

    A step whose events the historical-data package cannot turn into a return (an unknown
    adjustment, a dividend in another currency, an ambiguous correction) is refused with
    ``unusable_corporate_action``.
    With ``bridge_unusable`` it is held flat and listed in ``issues`` instead, for the caller to
    count or exclude."""
    rows = as_of_view(panel.rows, panel.as_of)
    pairs, firsts = _open_pairs(rows, panel)
    opens = {entity: {day: TAPE_START} for entity, day in firsts.items()}
    issues: list[TapeIssue] = []
    for pair in pairs:
        entity, session = pair.current.lifecycle, pair.current.day
        step, code = _step(pair)
        if code is not None:
            issues.append(TapeIssue(entity, session, code, bridged=step is None))
        opens[entity][session] = opens[entity][pair.before.day] * (1.0 + (step or 0.0))
    bridged = [issue for issue in issues if issue.bridged]
    if bridged and not bridge_unusable:
        worst = bridged[0]
        raise StrategyError(
            UNUSABLE_CORPORATE_ACTION,
            f"{len(bridged)} steps have no computable return, the first being {worst.entity} "
            f"into {worst.session} ({worst.code})",
        )
    return OpenTape(opens, tuple(issues), _settled_through(panel))


def _open_pairs(rows: AsOfView, panel: Panel) -> tuple[list[PricedPair], dict[str, str]]:
    """The historical-data package's pairs over opens, and each entity's first open session."""
    fields = replay_fields(panel.replay_policy)
    settled_name = {getattr(fields, name): name for name in _EVENT_FIELDS}
    opens: dict[tuple[str, str], float] = {}
    kept: list[PitRow] = []
    for row in rows.values():
        if row.dimension == DAILY:
            if row.field == "open":
                opens[(row.entity, row.event_time[:10])] = row.value
                continue
            if row.field in settled_name:
                # price_days reads the settled names only. A provisional row says "bar close"
                # whatever its download, so the settled twin's time orders it with corrections.
                name = settled_name[row.field]
                twin = rows.get((row.entity, name, row.event_time, row.dimension), row)
                known_at = max(row, twin, key=lambda r: r.known).known_at
                row = replace(row, field=name, known_at=known_at)
            elif row.field in _EVENT_FIELDS:
                continue  # the settled twin of a provisional field the policy reads
        kept.append(row)
    days = {(day.lifecycle, day.day): day for day in price_days(kept)}
    for key in opens.keys() - days.keys():
        days[key] = PriceDay(*key)
    priced = [replace(day, close=opens.get(key)) for key, day in sorted(days.items())]
    sessions = set(panel.sessions)
    firsts: dict[str, str] = {}
    for entity, day in sorted(key for key, value in opens.items() if value and value > 0):
        if day not in sessions:
            raise StrategyError(NON_SESSION_ROW, f"{entity} has an open on {day}, not a session")
        firsts.setdefault(entity, day)
    return priced_pairs(priced), firsts


def _step(pair: PricedPair) -> tuple[float | None, str | None]:
    """The total return over the pair, and the historical-data package's reason when it is
    missing or incomplete."""
    before, current = pair.before, pair.current
    events = (*pair.carried, current)
    for event in events:
        if event.event_problem:
            return None, event.event_problem
    try:
        value = span_total_return(
            before.close,  # the opens, see _open_pairs
            current.close,
            current.split,
            current.dividend,
            current.dividend_type,
            carried=pair.carried,
        )
    except ReturnRefused as error:
        return None, error.code
    spun = any(has_spin(event.dividend_type) for event in events)
    return value, CA_SPIN_VALUE_OMITTED if spun else None


def _settled_through(panel: Panel) -> str | None:
    if panel.replay_policy != "strict_settled":
        return panel.sessions[-1]
    settled = [s.session for s in panel.stamps if s.decision_time + EVENT_SETTLE <= panel.as_of]
    return settled[-1] if settled else None


@dataclass(frozen=True)
class TrailingVolume:
    """``dollar_volume``: session -> entity -> mean daily dollar volume over the window, the
    weight basis and the book's ``MarketInputs.dollar_volume``. A name with too few observed
    sessions is absent."""

    dollar_volume: Mapping[str, Mapping[str, float]]

    @property
    def adv_usd(self) -> dict[str, dict[str, float]]:
        """The same means as ``MarketInputs.adv_usd``, which must be above 0: average daily
        dollar volume is what the weight basis already is."""
        return {
            session: {entity: value for entity, value in levels.items() if value > 0}
            for session, levels in self.dollar_volume.items()
        }


def trailing_volume(
    panel: Panel, sessions: Iterable[str] | None = None, rule: UniverseRule | None = None
) -> TrailingVolume:
    """Mean raw close times raw volume over the latest 20 observed sessions, by default for
    every session of ``panel``. ``rule`` is the panel's, with its window, lookback and minimum
    number of observations. Unlike the panel's universe this includes names halted on the session
    itself."""
    chosen = rule or UniverseRule()
    wanted = panel.sessions if sessions is None else sessions
    entities = sorted({r.entity for r in panel.rows if r.field == "close" and r.dimension == DAILY})
    out: dict[str, dict[str, float]] = {}
    for view in panel.sweep(wanted):
        levels = {entity: trailing_dollar_volume(view, entity, chosen) for entity in entities}
        out[view.session] = {e: level for e, level in levels.items() if level is not None}
    return TrailingVolume(out)
