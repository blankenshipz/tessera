"""The ``tessera-trading-panel`` panel from point-in-time cuts, on the exchange calendar.

**Decision times** follow the panel package: the instant a session's closing rows are known. Its
generator uses 01:00 UTC the next day, which is 20:00 New York (standard time), four hours after a
regular close, when extended trading ends. So a session decides four hours after its own close:
20:00, or 17:00 on an early close. The vendor adapter, however, stamps daily rows 20:00 on *every*
day. When a close of an early-close session is first known between the two, that session decides
at 20:00; otherwise its own prices would be missing from its view. ``PanelBuild.day_end_sessions``
lists these. ``calendar="rows"`` (synthetic data only) takes the days that have a close as sessions
and uses the generator's own 01:00 UTC.

**Coverage.** Sessions run from the first to the last day with a close, widened to the spec's
``start_date`` and ``end_date``. Every one needs a close known by its decision time. Earlier rows
than ``start_date`` are kept, because features need history, and later ones than ``end_date``
because labels do. Daily and minute rows must be on sessions; other rows (reference, manifest) only
have to be outside the sealed window.

**Corrections** of a symbol the cuts do not hold are not applied, and are counted. They stay in the
panel as the rows they were.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from tessera_trading_historicaldata.hdnet import (
    DAY_END,
    DELIVERY_FIELD,
    ENTITY,
    LIFECYCLE_ENTITY,
    NEW_YORK,
)
from tessera_trading_historicaldata.sessions import (
    CALENDAR_END,
    CALENDAR_START,
    in_calendar_range,
    is_early_close,
    is_session,
    session_close,
    sessions_between,
)
from tessera_trading_panel import Panel, PitRow, SessionStamp
from tessera_trading_panel.synth import CLOSE_KNOWN, SYNTHETIC

from .corrected_rows import apply_corrections, outside_lifecycles
from .cut_reader import CUT_MANIFEST, CutInfo, inspect_cut, read_cut_rows
from .errors import (
    NON_SESSION_ROW,
    OUT_OF_CALENDAR_RANGE,
    SEGMENT_DIGEST_MISMATCH,
    SESSION_WITHOUT_ROWS,
    StrategyError,
)
from .spec import StrategySpec, validate_date_not_sealed

SYNTHETIC_FLAG_MISMATCH = "synthetic_flag_mismatch"
CUTS_DISAGREE = "cuts_disagree"
SECURITY_TYPES_UNMATCHED = "security_types_unmatched"

DEFAULT_REPLAY_POLICY = "provisional_all"  # the only one the feature table supports
CLOSE_TO_KNOWN = timedelta(hours=4)

_DAILY, _MINUTE = "1d", "1m"
_CROSS_SECTION = f"{ENTITY}xs:"
_CORRECTION = "correction."
_SYMBOL_FIELD = "lifecycle.symbol"


@dataclass(frozen=True)
class CorrectionCounts:
    """``rows`` counts correction rows (one per corrected cell), ``skipped`` those among them
    whose symbol is not in the cuts, ``outside_lifecycles`` those dated on a day no lifecycle of
    their symbol spans, and ``revisions`` the event rows the others added."""

    rows: int
    skipped: int
    skipped_symbols: tuple[str, ...]
    outside_lifecycles: int
    revisions: int
    # Priced lifecycles without a symbol row: a skipped correction may have been for one of them.
    lifecycles_without_symbol: int


@dataclass(frozen=True)
class PanelBuild:
    """``panel_digest`` is the panel's own and covers rows, sessions, policy, sources and label."""

    panel: Panel
    panel_digest: str
    sessions: tuple[str, ...]
    day_end_sessions: tuple[str, ...]
    cuts: tuple[CutInfo, ...]
    corrections: CorrectionCounts

    @property
    def cut_ids(self) -> tuple[str, ...]:
        return tuple(cut.cut_id for cut in self.cuts)


def panel_from_cut(
    cuts: str | Path | Sequence[str | Path],
    spec: StrategySpec,
    *,
    replay_policy: str = DEFAULT_REPLAY_POLICY,
    security_types: Mapping[str, str] | None = None,
) -> PanelBuild:
    """The panel of one ``vintages`` cut directory, or of several with the same ``as_of``.

    ``replay_policy`` is the panel's (which releases of volume and events a decision reads), not the
    spec's field of that name, which says where orders fill.

    ``security_types`` (price entity to vendor type) goes on the panel, and so into its digest.
    Every universe built from the panel then keeps common stock only, unless its rule says
    otherwise. Types that name none of the cuts' priced entities are refused."""
    directories = [Path(cuts)] if isinstance(cuts, str | Path) else [Path(cut) for cut in cuts]
    infos = tuple(inspect_cut(directory) for directory in directories)
    if len({info.as_of for info in infos}) != 1:
        raise StrategyError(CUTS_DISAGREE, "a panel needs one or more cuts, all with one as_of")
    sources = _sources(directories, infos, spec)

    raw = [
        PitRow.of(row)
        for directory, info in zip(directories, infos, strict=True)
        for row in _pinned_rows(directory, info)
    ]
    for day in sorted({row.event_time[:10] for row in raw}):
        validate_date_not_sealed(day, spec.sealed_window_start)
    rows, corrections = _corrected(raw)

    closes: dict[str, list[datetime]] = {}
    for row in rows:
        if (
            row.field == "close"
            and row.dimension == _DAILY
            and not row.retracted
            and row.event_time.endswith("T00:00:00Z")  # the only form the panel reads
        ):
            closes.setdefault(row.event_time[:10], []).append(row.known)
    if not closes:
        raise StrategyError(SESSION_WITHOUT_ROWS, "the cuts have no daily close")
    if security_types is not None:
        priced = {row.entity for row in rows if row.field == "close" and row.dimension == _DAILY}
        if priced.isdisjoint(security_types):
            raise StrategyError(
                SECURITY_TYPES_UNMATCHED, "the security types name no entity the cuts price"
            )
    traded = _traded_days(rows)
    if spec.calendar == "rows":
        stamps, day_end = _row_stamps(traded, closes), ()
    else:
        stamps, day_end = _exchange_stamps(spec, traded, closes)
    for stamp in stamps:
        if stamp.session not in closes:
            raise StrategyError(SESSION_WITHOUT_ROWS, f"{stamp.session} has no daily close")
        if min(closes[stamp.session]) > stamp.decision_time:
            raise StrategyError(
                SESSION_WITHOUT_ROWS,
                f"no close of {stamp.session} is known by its decision time",
            )

    panel = Panel(
        stamps=stamps,
        rows=rows,
        as_of=infos[0].as_of,
        replay_policy=replay_policy,
        sources=sources,
        label=SYNTHETIC if spec.synthetic else None,
        universe_size=spec.universe_size,
        security_types=security_types,
    )
    return PanelBuild(panel, panel.digest, panel.sessions, day_end, infos, corrections)


def _pinned_rows(directory: Path, info: CutInfo) -> Iterable[dict[str, Any]]:
    rows = read_cut_rows(directory)
    if inspect_cut(directory) != info:
        raise StrategyError(SEGMENT_DIGEST_MISMATCH, f"{directory} changed while it was read")
    return rows


def _sources(
    directories: list[Path], infos: tuple[CutInfo, ...], spec: StrategySpec
) -> tuple[dict[str, Any], ...]:
    """The connectors the manifests list, once each. The spec's synthetic flag must match them:
    the flag relaxes the calendar, and it is what labels the panel as not being market data."""
    found: dict[str, dict[str, Any]] = {}
    for directory, info in zip(directories, infos, strict=True):
        content = (directory / CUT_MANIFEST).read_bytes()
        if hashlib.sha256(content).hexdigest() != info.manifest_sha256:
            raise StrategyError(SEGMENT_DIGEST_MISMATCH, f"{directory} changed while it was read")
        listed = json.loads(content).get("sources")
        if not isinstance(listed, list) or not all(isinstance(item, dict) for item in listed):
            raise StrategyError(SEGMENT_DIGEST_MISMATCH, f"{directory} has no list of sources")
        found |= {json.dumps(item, sort_keys=True): item for item in listed}
    sources = tuple(found[key] for key in sorted(found))
    synthetic = [source.get("licence_label") == SYNTHETIC for source in sources]
    if spec.synthetic and not (synthetic and all(synthetic)):
        raise StrategyError(
            SYNTHETIC_FLAG_MISMATCH, "the spec is synthetic, but not every source of the cuts is"
        )
    if not spec.synthetic and any(synthetic):
        raise StrategyError(
            SYNTHETIC_FLAG_MISMATCH, "a source is synthetic, but the spec does not say so"
        )
    return sources


def _corrected(raw: list[PitRow]) -> tuple[tuple[PitRow, ...], CorrectionCounts]:
    """Apply the corrections of the symbols the cuts hold.

    A symbol is held when a ``lifecycle.symbol`` row names it. One priced only on its own
    cross-section entity is also passed on, and so refused: its events are known to be wrong and
    there is no lifecycle to correct."""
    named: set[str] = set()
    with_symbol: set[str] = set()
    priced: set[str] = set()
    for row in raw:
        if row.retracted:
            continue
        if row.field == _SYMBOL_FIELD and row.value:
            named.add(str(row.value))
            with_symbol.add(row.entity)
        elif row.dimension == _DAILY and row.field != DELIVERY_FIELD:
            priced.add(row.entity)
    kept: list[PitRow] = []
    skipped: list[PitRow] = []
    count = 0
    for row in raw:
        if row.field.startswith(_CORRECTION) and row.entity.startswith(_CROSS_SECTION):
            count += 1
            if row.entity.removeprefix(_CROSS_SECTION) not in named and row.entity not in priced:
                skipped.append(row)
                continue
        kept.append(row)
    corrected = apply_corrections(kept)
    counts = CorrectionCounts(
        rows=count,
        skipped=len(skipped),
        skipped_symbols=tuple(sorted({row.entity.removeprefix(_CROSS_SECTION) for row in skipped})),
        outside_lifecycles=outside_lifecycles(kept),
        revisions=len(corrected) - len(kept),
        lifecycles_without_symbol=sum(
            entity.startswith(LIFECYCLE_ENTITY) for entity in priced - with_symbol
        ),
    )
    return (*corrected, *skipped), counts


def _traded_days(rows: Iterable[PitRow]) -> dict[str, PitRow]:
    """Every day that daily or minute rows are dated on, with one such row."""
    days: dict[str, PitRow] = {}
    for row in rows:
        if row.dimension == _DAILY and row.field != DELIVERY_FIELD:
            days.setdefault(row.event_time[:10], row)
        elif row.dimension == _MINUTE:  # evening minutes are on the next UTC day
            local = datetime.fromisoformat(row.event_time).astimezone(NEW_YORK)
            days.setdefault(local.date().isoformat(), row)
    return days


def _in_range(day: str, what: str) -> None:
    if not in_calendar_range(day):
        raise StrategyError(
            OUT_OF_CALENDAR_RANGE,
            f"{what} {day} is outside the exchange calendar, {CALENDAR_START} to {CALENDAR_END}",
        )


def _not_a_session(day: str, row: PitRow) -> StrategyError:
    return StrategyError(NON_SESSION_ROW, f"{row.entity} {row.field} is dated {day}, no session")


def _row_stamps(
    traded: dict[str, PitRow], closes: dict[str, list[datetime]]
) -> tuple[SessionStamp, ...]:
    for day in sorted(traded):
        if day not in closes or date.fromisoformat(day).weekday() > 4:
            raise _not_a_session(day, traded[day])
    return tuple(
        SessionStamp(
            day,
            datetime.combine(date.fromisoformat(day) + timedelta(days=1), CLOSE_KNOWN, UTC),
        )
        for day in sorted(closes)
    )


def _exchange_stamps(
    spec: StrategySpec, traded: dict[str, PitRow], closes: dict[str, list[datetime]]
) -> tuple[tuple[SessionStamp, ...], tuple[str, ...]]:
    for name in ("start_date", "end_date"):
        if getattr(spec, name) is not None:
            _in_range(getattr(spec, name), name)
    for day in sorted(traded):
        _in_range(day, f"a row of {traded[day].entity} dated")
        if not is_session(day):
            raise _not_a_session(day, traded[day])
    first = min(filter(None, (spec.start_date, min(closes))))
    last = max(filter(None, (spec.end_date, max(closes))))
    stamps: list[SessionStamp] = []
    at_day_end: list[str] = []
    for session in sessions_between(first, last):
        day = session.isoformat()
        moment = _new_york(session, session_close(session)) + CLOSE_TO_KNOWN
        if is_early_close(session):
            day_end = _new_york(session, DAY_END)
            if any(moment < known <= day_end for known in closes.get(day, ())):
                moment = day_end
                at_day_end.append(day)
        stamps.append(SessionStamp(day, moment))
    return tuple(stamps), tuple(at_day_end)


def _new_york(day: date, wall_clock: time) -> datetime:
    """In UTC, so that adding hours adds elapsed time."""
    return datetime.combine(day, wall_clock, NEW_YORK).astimezone(UTC)
