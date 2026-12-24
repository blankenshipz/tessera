"""The market state at a decision time, from what was known by then.

A state is a fixed list of numbers about the whole market. Each comes with a report of what it was
computed from, or the reason it is missing. A missing value is ``None``: it is never set to zero
and never carried forward past the configured age.

**Point in time.** Only sessions whose decision time is at or before ``as_of`` and releases whose
``known_at`` is at or before it are read, and of several releases of one value the latest of those.
Later rows cannot change a state, not even its reasons: a series that is published later is simply
``absent`` until then, because saying more would disclose the future row.

====================== =====================================================================
Feature                Definition (``t`` is the latest session with a decision by ``as_of``)
====================== =====================================================================
market_volatility_20   sample standard deviation of the daily market return, 20 sessions to t
market_volatility_60   the same over 60 sessions
return_dispersion      sample standard deviation across names of their returns into t
average_correlation_60 mean pairwise correlation of names with a return on all 60 sessions
market_return_60       the daily market return compounded over 60 sessions
momentum_return_60     mean over those same names of each name's own compounded return
treasury_10y           latest 10-year yield, in the series' units (percent)
treasury_2y            latest 2-year yield
treasury_slope_10y_2y  10-year minus 2-year yield on the latest day that has both
vix_level              latest VIX close
vix_slope              3-month VIX minus VIX on the latest day that has both
credit_spread          latest Baa corporate yield spread over the 10-year Treasury
====================== =====================================================================

The daily market return is the equal-weight mean over every name with a return that session, or
the caller's own market series. Volatilities are per session, not annualised. Market return and
momentum differ in rebalancing: the first is rebalanced to equal weights each day, the second holds
each name for the whole window, and so covers only names that traded throughout it.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from functools import cached_property
from typing import Any

from tessera_trading_panel import (
    Panel,
    PanelRefused,
    PitRow,
    SessionStamp,
    SessionView,
    as_of_view,
    canonical_bytes,
    session_return,
)

from ._common import (
    MarketStateRefused,
    digest,
    finite,
    parse_utc,
    peer_refusals,
    utc_text,
    whole,
)

STATE_VERSION = "tessera-trading-marketstate-v1"

MARKET_FEATURES = (
    "market_volatility_20",
    "market_volatility_60",
    "return_dispersion",
    "average_correlation_60",
    "market_return_60",
    "momentum_return_60",
)
RATE_FEATURES = ("treasury_10y", "treasury_2y", "treasury_slope_10y_2y")
OPTIONAL_FEATURES = ("vix_level", "vix_slope", "credit_spread")
FEATURES = (*MARKET_FEATURES, *RATE_FEATURES, *OPTIONAL_FEATURES)

SHORT, LONG = 20, 60
RETURNS = "returns"  # the source name of the market features
SERIES_FIELD = "value"
SESSION_UNKNOWN = "session_unknown"  # skipped return: its day is not in the table's calendar

# Why a value is missing.
ABSENT = "absent"  # no number of the series is known at as_of
STALE = "stale"  # the latest known number is older than the configured age
NO_COMMON_DAY = "no_common_day"  # both series of a difference are known, but for no shared day
COMMON_DAY_STALE = "common_day_stale"  # both are fresh, but the latest day they share is too old
NOT_YET_KNOWN = "not_yet_known"  # the latest session is over but its returns are not known
SHORT_HISTORY = "insufficient_history"  # fewer sessions than the window needs
GAP = "gap"  # a session inside the window has no market return, or too few returns for one
TOO_FEW_NAMES = "too_few_names"  # fewer names than min_names have the returns needed
CONSTANT = "constant"  # normalisation only: the earlier values do not vary, so have no scale
REASONS = (
    ABSENT,
    STALE,
    NO_COMMON_DAY,
    COMMON_DAY_STALE,
    NOT_YET_KNOWN,
    SHORT_HISTORY,
    GAP,
    TOO_FEW_NAMES,
    CONSTANT,
)


# -- configuration ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SeriesRule:
    """One macro series and the most days its latest observation may be behind ``as_of``.

    The age counts from the day the number is for, not from its publication, so it includes the
    publication lag."""

    entity: str
    max_age_days: int = 10

    def __post_init__(self) -> None:
        if not isinstance(self.entity, str) or not self.entity:
            raise MarketStateRefused("parameter_invalid", "a series needs an entity")
        whole(self.max_age_days, "max_age_days", 0)


@dataclass(frozen=True)
class StateConfig:
    """Which features a state has, and where the macro ones come from. ``min_names`` is the fewest
    names a cross-section may have; ``max_session_age_days`` is how old the latest session may be
    before the market features are stale."""

    features: tuple[str, ...] = FEATURES
    treasury_10y: SeriesRule = SeriesRule("fred:DGS10")
    treasury_2y: SeriesRule = SeriesRule("fred:DGS2")
    vix: SeriesRule = SeriesRule("fred:VIXCLS")
    vix_3m: SeriesRule = SeriesRule("fred:VXVCLS")
    credit_spread: SeriesRule = SeriesRule("fred:BAA10Y")
    min_names: int = 5
    max_session_age_days: int = 7

    def __post_init__(self) -> None:
        features = tuple(self.features)
        if not features or len(set(features)) != len(features) or set(features) - set(FEATURES):
            raise MarketStateRefused(
                "parameter_invalid", f"features are distinct names out of {', '.join(FEATURES)}"
            )
        object.__setattr__(self, "features", features)
        for name in ("treasury_10y", "treasury_2y", "vix", "vix_3m", "credit_spread"):
            if not isinstance(getattr(self, name), SeriesRule):
                raise MarketStateRefused("parameter_invalid", f"{name} must be a SeriesRule")
        whole(self.min_names, "min_names", 2)
        whole(self.max_session_age_days, "max_session_age_days", 0)

    def series(self, feature: str) -> tuple[SeriesRule, ...]:
        """The series behind a macro feature: one, or the two whose difference it is."""
        return {
            "treasury_10y": (self.treasury_10y,),
            "treasury_2y": (self.treasury_2y,),
            "treasury_slope_10y_2y": (self.treasury_10y, self.treasury_2y),
            "vix_level": (self.vix,),
            "vix_slope": (self.vix_3m, self.vix),
            "credit_spread": (self.credit_spread,),
        }[feature]

    @cached_property
    def digest(self) -> str:
        return digest(asdict(self))


# -- returns ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class ReturnTable:
    """One-session returns computed elsewhere, for callers without a price panel.

    ``rows`` are dated rows in any form ``PitRow.of`` reads: ``entity`` is the name, ``event_time``
    the session's day at 00:00 UTC, ``value`` the return into that session as a fraction and
    ``known_at`` when it was known. A revised return is a second row with a later ``known_at``.
    An ``event_time`` other than midnight is refused (``return_time_invalid``), and so are two rows
    for one name and day that do not revise each other (``return_ambiguous``).
    A known return dated between two sessions of the window, on a day that is not a session, is left
    out and counted as ``session_unknown`` in the state's ``skipped_returns``.
    ``market_entity`` names the rows that hold the market's own return, if there are any; they are
    not counted as a name."""

    stamps: tuple[SessionStamp, ...]
    rows: tuple[PitRow, ...]
    market_entity: str | None = None
    field: str = "return"
    label: str | None = None

    def __post_init__(self) -> None:
        stamps = tuple(self.stamps)
        if not all(isinstance(stamp, SessionStamp) for stamp in stamps):
            raise MarketStateRefused("parameter_invalid", "stamps must be SessionStamp entries")
        for before, after in zip(stamps, stamps[1:], strict=False):
            if before.session >= after.session or before.decision_time >= after.decision_time:
                raise MarketStateRefused(
                    "sessions_unordered", f"sessions are not increasing at {after.session}"
                )
        with peer_refusals():
            rows = tuple(PitRow.of(row) for row in self.rows)
        rows = tuple(row for row in rows if row.field == self.field)
        for row in rows:
            if row.event_time[10:] != "T00:00:00Z":
                raise MarketStateRefused(
                    "return_time_invalid", f"{row.entity} at {row.event_time} is not at 00:00 UTC"
                )
        object.__setattr__(self, "stamps", stamps)
        object.__setattr__(self, "rows", rows)


@dataclass(frozen=True)
class _Known:
    """Returns known at one time over the last ``LONG`` sessions; one mapping per session.
    ``market_missing`` is why a supplied market series lacks the latest session, if it does."""

    sessions: tuple[str, ...]
    names: tuple[Mapping[str, float], ...]
    market: tuple[float | None, ...]
    skipped: Counter = field(default_factory=Counter)
    market_missing: str | None = None

    @cached_property
    def complete(self) -> dict[str, tuple[float, ...]]:
        """The names with a return on every session here, and those returns."""
        shared = set(self.names[0]).intersection(*self.names[1:]) if self.names else set()
        return {name: tuple(day[name] for day in self.names) for name in sorted(shared)}


def _mean(values: Sequence[float]) -> float:
    return math.fsum(values) / len(values)


def _sessions(stamps: Sequence[SessionStamp], *, priced: bool) -> Sequence[SessionStamp]:
    """The sessions of the longest window. A panel's first has no price before it, so no return."""
    return stamps[1:][-LONG:] if priced else stamps[-LONG:]


def _panel_returns(view: SessionView) -> tuple[tuple[Mapping[str, float], ...], Counter]:
    """Each session's total returns by name. As in the panel's betas, a return that spans a halt,
    that is refused, or whose split and dividend rows are not settled is not an observation. Each
    one left out is counted under its reason."""
    names, skipped = [], Counter()
    for stamp in _sessions(view.stamps, priced=True):
        found: dict[str, float] = {}
        for entity in view.rows.entities("close", stamp.session):
            try:
                item = session_return(view, entity, stamp.session)
            except PanelRefused as error:
                if error.code == "returns_package_absent":
                    raise
                skipped[error.code] += 1
                continue
            if item is None:
                continue  # the first price of the name: there is no return into it
            if not item.events_settled:
                skipped["events_unsettled"] += 1
            elif not item.adjacent:
                skipped["spans_halt"] += 1
            else:
                found[entity] = item.value
        names.append(found)
    return tuple(names), skipped


def _table_returns(
    table: ReturnTable, stamps: Sequence[SessionStamp], as_of: datetime
) -> tuple[tuple[Mapping[str, float], ...], tuple[float | None, ...], str | None, Counter]:
    """Returns by name, the supplied market's, why its latest one is missing, and the returns left
    out because their day lies inside the window but is not a session."""
    names: dict[str, dict[str, float]] = {stamp.session: {} for stamp in stamps}
    market: dict[str, float] = {}
    market_missing = ABSENT
    skipped: Counter = Counter()
    seen: set[tuple[str, str]] = set()
    for row in as_of_view(table.rows, as_of).values():
        day = row.event_time[:10]
        if (row.entity, day) in seen:  # the view keeps one row per dimension
            raise MarketStateRefused("return_ambiguous", f"{row.entity} has two rows for {day}")
        seen.add((row.entity, day))
        if row.entity == table.market_entity and row.value is not None:
            market_missing = NOT_YET_KNOWN
        if row.value is None:
            continue
        if day not in names:
            if stamps and stamps[0].session < day < stamps[-1].session:
                skipped[SESSION_UNKNOWN] += 1
            continue
        value = finite(row.value, f"{row.entity} return {day}")
        if value < -1:
            raise MarketStateRefused("return_invalid", f"{row.entity} on {day} is below -1")
        if row.entity == table.market_entity:
            market[day] = value
        else:
            names[day][row.entity] = value
    if stamps and stamps[-1].session in market:
        market_missing = None
    given = tuple(market.get(day) for day in names)
    return tuple(names.values()), given, market_missing, skipped


def _known_returns(
    source: Panel | ReturnTable, as_of: datetime, config: StateConfig
) -> tuple[SessionStamp, _Known]:
    stamps = [stamp for stamp in source.stamps if stamp.decision_time <= as_of]
    if not stamps:
        raise MarketStateRefused("no_session", f"no decision was made by {utc_text(as_of)}")
    window = _sessions(stamps, priced=isinstance(source, Panel))
    market_missing = None
    if isinstance(source, Panel):
        names, skipped = _panel_returns(source.view(stamps[-1].session, as_of))
        given: tuple[float | None, ...] | None = None
    else:
        names, given, market_missing, skipped = _table_returns(source, window, as_of)
        if source.market_entity is None:
            given = market_missing = None
    if given is None:
        given = tuple(
            _mean([day[name] for name in sorted(day)]) if len(day) >= config.min_names else None
            for day in names
        )
    sessions = tuple(stamp.session for stamp in window)
    return stamps[-1], _Known(sessions, names, given, skipped, market_missing)


def _returns_definition(source: Panel | ReturnTable) -> str:
    """What the returns are. Panels under two replay policies, or tables of two fields, hold
    different returns even when everything else about the states is the same."""
    if isinstance(source, Panel):
        return f"panel:{source.replay_policy}"
    return f"table:{source.field}"


# -- records ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class SourceUse:
    """What one feature read from one source. ``observed`` is the day of the value used, or of the
    latest one when there is none, and ``age_days`` how far that day (a session's decision time,
    for returns) is behind ``as_of``. ``reason`` is about this source alone. ``count`` is the names
    or sessions found, where that is what decides."""

    source: str
    reason: str | None = None
    observed: str | None = None
    known_at: str | None = None
    age_days: float | None = None
    count: int | None = None

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class FeatureValue:
    """``value`` is ``None`` exactly when ``reason`` is given."""

    feature: str
    value: float | None
    reason: str | None
    optional: bool
    sources: tuple[SourceUse, ...]

    def to_json(self) -> dict[str, Any]:
        return {**asdict(self), "sources": [source.to_json() for source in self.sources]}


@dataclass(frozen=True)
class MarketState:
    """The state at ``as_of``, whose latest decided session is ``session``. ``skipped_returns``
    counts, per reason, the returns in the window that were left out. ``market_entity`` is the
    supplied market series, or ``None`` for the equal-weight mean. ``returns_definition`` is what
    the returns are: ``panel:<replay_policy>`` or ``table:<field>``."""

    session: str
    as_of: str
    features: tuple[FeatureValue, ...]
    names: int  # with a return into ``session``
    skipped_returns: tuple[tuple[str, int], ...]
    config_digest: str
    returns_definition: str
    data_label: str | None = None
    market_entity: str | None = None

    @cached_property
    def definition_digest(self) -> str:
        """How the values are defined. States are comparable only when this is the same."""
        return _definition("raw", self, None)

    @property
    def values(self) -> dict[str, float | None]:
        return {item.feature: item.value for item in self.features}

    @property
    def available(self) -> tuple[str, ...]:
        return tuple(item.feature for item in self.features if item.reason is None)

    @property
    def missing(self) -> dict[str, str]:
        """The reason of every feature without a value."""
        return {item.feature: item.reason for item in self.features if item.reason is not None}

    @property
    def missing_series(self) -> dict[str, str]:
        """The macro series that are absent or stale, whichever features need them."""
        return {
            use.source: use.reason
            for item in self.features
            for use in item.sources
            if use.reason is not None and use.source != RETURNS
        }

    def to_json(self) -> dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "session": self.session,
            "as_of": self.as_of,
            "features": [item.to_json() for item in self.features],
            "available": list(self.available),
            "missing": self.missing,
            "missing_series": self.missing_series,
            "names": self.names,
            "skipped_returns": dict(self.skipped_returns),
            "config_digest": self.config_digest,
            "returns_definition": self.returns_definition,
            "definition_digest": self.definition_digest,
            "data_label": self.data_label,
            "market_entity": self.market_entity,
        }

    def canonical_bytes(self) -> bytes:
        return canonical_bytes(self.to_json())

    @property
    def digest(self) -> str:
        return digest(self.to_json())


# -- market features -------------------------------------------------------------------------


def _deviation(values: Sequence[float]) -> float:
    centre = _mean(values)
    return math.sqrt(math.fsum((v - centre) ** 2 for v in values) / (len(values) - 1))


def _compound(values: Sequence[float]) -> float:
    return math.prod(1.0 + value for value in values) - 1.0


def _unit_length(series: Iterable[Sequence[float]]) -> list[list[float]]:
    """The series that vary, centred and scaled to unit length."""
    scaled = []
    for values in series:
        if min(values) == max(values):
            continue
        centre = _mean(values)
        length = math.sqrt(math.fsum((v - centre) ** 2 for v in values))
        if length > 0:
            scaled.append([(v - centre) / length for v in values])
    return scaled


def average_correlation(series: Sequence[Sequence[float]]) -> float | None:
    """The mean correlation over all pairs of equally long ``series``; ``None`` with fewer than
    two that vary. A constant series has no correlation and is left out."""
    return _mean_correlation(_unit_length(series))


def _mean_correlation(scaled: Sequence[Sequence[float]]) -> float | None:
    """The squared length of the sum of unit-length series is the sum of all entries of their
    correlation matrix. So the exact mean takes one pass, not one per pair."""
    count = len(scaled)
    if count < 2:
        return None
    total = math.fsum(math.fsum(column) ** 2 for column in zip(*scaled, strict=True))
    return (total - count) / (count * (count - 1))


def _market_feature(feature: str, known: _Known, config: StateConfig) -> tuple:
    """``(value, reason, count)``."""
    if not known.sessions:
        return None, SHORT_HISTORY, 0
    if feature == "return_dispersion":
        today = known.names[-1]
        if not today:
            return None, NOT_YET_KNOWN, 0
        if len(today) < config.min_names:
            return None, TOO_FEW_NAMES, len(today)
        return _deviation([today[name] for name in sorted(today)]), None, len(today)
    window = SHORT if feature == "market_volatility_20" else LONG
    if len(known.sessions) < window:
        return None, SHORT_HISTORY, len(known.sessions)
    if feature in ("average_correlation_60", "momentum_return_60"):
        if not known.names[-1]:
            return None, NOT_YET_KNOWN, 0
        rows: Sequence[Sequence[float]] = list(known.complete.values())
        if feature == "average_correlation_60":
            rows = _unit_length(rows)  # a constant name has no correlation, so it does not count
        if len(rows) < config.min_names:
            return None, TOO_FEW_NAMES, len(rows)
        if feature == "average_correlation_60":
            return _mean_correlation(rows), None, len(rows)
        return _mean([_compound(row) for row in rows]), None, len(rows)
    market = known.market[-window:]
    found = [value for value in market if value is not None]
    if market[-1] is None:
        if known.market_missing is not None:
            return None, known.market_missing, len(found)
        # Some names may be known already, but too few to stand for the market.
        return None, TOO_FEW_NAMES if known.names[-1] else NOT_YET_KNOWN, len(found)
    if len(found) < window:
        return None, GAP, len(found)
    value = _compound(found) if feature == "market_return_60" else _deviation(found)
    return value, None, len(found)


# -- macro features --------------------------------------------------------------------------


def _by_series(
    rows: Iterable[Any], as_of: datetime, config: StateConfig
) -> dict[str, dict[str, PitRow]]:
    """Per configured series, the numbers known at ``as_of`` by the day they are for. FRED's
    missing value (``None``) is not a number, so such a day is not here."""
    macro = [name for name in config.features if name not in MARKET_FEATURES]
    wanted = {rule.entity for name in macro for rule in config.series(name)}
    chosen = [
        row for row in map(PitRow.of, rows) if row.entity in wanted and row.field == SERIES_FIELD
    ]
    out: dict[str, dict[str, PitRow]] = {entity: {} for entity in wanted}
    for row in as_of_view(chosen, as_of).values():
        if row.value is None or parse_utc(row.event_time) > as_of:
            continue
        finite(row.value, f"{row.entity} {row.event_time}")
        if row.event_time[10:] != "T00:00:00Z":
            raise MarketStateRefused(
                "series_time_invalid", f"{row.entity} at {row.event_time} is not at 00:00 UTC"
            )
        if row.event_time in out[row.entity]:  # the view keeps one row per dimension
            raise MarketStateRefused(
                "series_ambiguous", f"{row.entity} has two values for {row.event_time[:10]}"
            )
        out[row.entity][row.event_time] = row
    return out


def _use(rule: SeriesRule, row: PitRow | None, as_of: datetime) -> SourceUse:
    if row is None:
        return SourceUse(rule.entity, ABSENT)
    age = as_of - parse_utc(row.event_time)
    return SourceUse(
        rule.entity,
        STALE if age > timedelta(days=rule.max_age_days) else None,
        row.event_time[:10],
        row.known_at,
        age / timedelta(days=1),
    )


def _macro_feature(
    feature: str, series: Mapping[str, Mapping[str, PitRow]], as_of: datetime, config: StateConfig
) -> FeatureValue:
    rules = config.series(feature)
    held = [series[rule.entity] for rule in rules]
    latest = [days[max(days)] if days else None for days in held]
    uses = tuple(_use(rule, row, as_of) for rule, row in zip(rules, latest, strict=True))
    reason = next((use.reason for use in uses if use.reason is not None), None)
    value = None
    if reason is None:
        # A difference is taken on one day for both legs, never across two days.
        shared = set(held[0]).intersection(*held[1:])
        if shared:
            rows = [days[max(shared)] for days in held]
            common = tuple(_use(rule, row, as_of) for rule, row in zip(rules, rows, strict=True))
            if any(use.reason is not None for use in common):
                reason = COMMON_DAY_STALE  # each series is fresh, so ``uses`` stays as it is
            else:
                uses = common
        else:
            reason = NO_COMMON_DAY
    if reason is None:
        numbers = [float(row.value) for row in rows]
        value = numbers[0] - numbers[1] if len(numbers) == 2 else numbers[0]
        finite(value, feature)
    return FeatureValue(feature, value, reason, feature in OPTIONAL_FEATURES, uses)


# -- builders --------------------------------------------------------------------------------


def build_state(
    returns: Panel | ReturnTable,
    macro_rows: Iterable[Any] = (),
    *,
    as_of: str | datetime,
    config: StateConfig | None = None,
) -> MarketState:
    """The state at ``as_of``, a UTC time. ``macro_rows`` are dated rows in any form ``PitRow.of``
    reads, such as the FRED connector's; rows of other series are ignored."""
    config = config or StateConfig()
    with peer_refusals():
        moment = parse_utc(as_of, "as_of")
        stamp, known = _known_returns(returns, moment, config)
        series = _by_series(macro_rows, moment, config)
        age = moment - stamp.decision_time
        old = age > timedelta(days=config.max_session_age_days)
        features = []
        for feature in config.features:
            if feature not in MARKET_FEATURES:
                features.append(_macro_feature(feature, series, moment, config))
                continue
            value, reason, count = _market_feature(feature, known, config)
            if old:
                value, reason = None, STALE
            if value is not None:
                finite(value, feature)  # finite returns can compound to an infinite one
            use = SourceUse(
                RETURNS, reason, stamp.session, age_days=age / timedelta(days=1), count=count
            )
            features.append(FeatureValue(feature, value, reason, False, (use,)))
    return MarketState(
        session=stamp.session,
        as_of=utc_text(moment),
        features=tuple(features),
        names=len(known.names[-1]) if known.names else 0,
        skipped_returns=tuple(sorted(known.skipped.items())),
        config_digest=config.digest,
        returns_definition=_returns_definition(returns),
        data_label=returns.label,
        market_entity=getattr(returns, "market_entity", None),
    )


def build_states(
    returns: Panel | ReturnTable,
    macro_rows: Iterable[Any] = (),
    *,
    sessions: Iterable[str] | None = None,
    config: StateConfig | None = None,
) -> tuple[MarketState, ...]:
    """One state per session (default: every session), each at its own decision time and so from
    its own as-of view. Nothing is shared between them."""
    with peer_refusals():
        rows = tuple(PitRow.of(row) for row in macro_rows)
    times = {stamp.session: stamp.decision_time for stamp in returns.stamps}
    wanted = list(times) if sessions is None else sorted(set(sessions))
    if unknown := [session for session in wanted if session not in times]:
        raise MarketStateRefused("session_unknown", f"{unknown[0]!r} is not a session")
    return tuple(
        build_state(returns, rows, as_of=times[session], config=config) for session in wanted
    )


# -- normalisation ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NormalisationRule:
    """``window`` earlier states, or all of them with ``None`` (expanding). At least
    ``min_observations`` of them must have the feature."""

    window: int | None = None
    min_observations: int = 60

    def __post_init__(self) -> None:
        whole(self.min_observations, "min_observations", 2)
        if self.window is not None and whole(self.window, "window") < self.min_observations:
            raise MarketStateRefused("parameter_invalid", "needs min_observations <= window")


@dataclass(frozen=True)
class NormalisedState:
    """A state's values as distances from the mean of *earlier* states, in their standard
    deviations. ``missing`` has the reason of every ``None``. The configuration, returns
    definition, market series and label are those of the states it was made from."""

    session: str
    as_of: str
    items: tuple[tuple[str, float | None, str | None], ...]  # feature, value, reason
    state_digest: str
    config_digest: str
    returns_definition: str
    rule: NormalisationRule
    data_label: str | None = None
    market_entity: str | None = None

    @cached_property
    def definition_digest(self) -> str:
        """As for a state, with the normalisation rule; never equal to that of a raw state."""
        return _definition("normalised", self, self.rule)

    @property
    def values(self) -> dict[str, float | None]:
        return {feature: value for feature, value, _ in self.items}

    @property
    def missing(self) -> dict[str, str]:
        return {feature: reason for feature, _, reason in self.items if reason is not None}

    def to_json(self) -> dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "session": self.session,
            "as_of": self.as_of,
            "values": self.values,
            "missing": self.missing,
            "state_digest": self.state_digest,
            "config_digest": self.config_digest,
            "returns_definition": self.returns_definition,
            "normalisation": asdict(self.rule),
            "definition_digest": self.definition_digest,
            "data_label": self.data_label,
            "market_entity": self.market_entity,
        }

    def canonical_bytes(self) -> bytes:
        return canonical_bytes(self.to_json())


def _definition(
    kind: str, state: MarketState | NormalisedState, rule: NormalisationRule | None
) -> str:
    return digest(
        {
            "version": STATE_VERSION,
            "kind": kind,
            "config_digest": state.config_digest,
            "returns_definition": state.returns_definition,
            "market_entity": state.market_entity,
            "normalisation": None if rule is None else asdict(rule),
        }
    )


def check_alike(states: Sequence[Any]) -> None:
    """All states have one definition and one data label. A state without either is not taken to
    match one that has it: made-up data must not pass unnoticed into a real history."""
    for state in states:
        if state.definition_digest != states[0].definition_digest:
            raise MarketStateRefused(
                "config_mismatch",
                f"{state.session} is defined otherwise than {states[0].session}: another "
                "configuration, kind of returns, market series or normalisation",
            )
        if state.data_label != states[0].data_label:
            raise MarketStateRefused(
                "label_mismatch",
                f"{state.session} is labelled {state.data_label!r} and {states[0].session} "
                f"{states[0].data_label!r}",
            )


def check_order(states: Sequence[Any]) -> None:
    for before, after in zip(states, states[1:], strict=False):
        if before.session >= after.session or (
            parse_utc(before.as_of, "as_of") >= parse_utc(after.as_of, "as_of")
        ):
            raise MarketStateRefused("states_unordered", f"not increasing at {after.session}")


def normalise_states(
    states: Iterable[MarketState], rule: NormalisationRule | None = None
) -> tuple[NormalisedState, ...]:
    """Each state against the states before it. Its own value is not in the mean or the scale, and
    no later state is read, so appending states changes none of the earlier results."""
    states, rule = tuple(states), rule or NormalisationRule()
    check_order(states)
    check_alike(states)
    rows = [state.values for state in states]
    out = []
    for index, state in enumerate(states):
        first = 0 if rule.window is None else max(0, index - rule.window)
        items = []
        for feature, value in rows[index].items():
            past = [row[feature] for row in rows[first:index] if row[feature] is not None]
            reason = state.missing.get(feature)
            if reason is None and len(past) < rule.min_observations:
                reason = SHORT_HISTORY
            scaled = None
            with peer_refusals():
                scale = 0.0 if reason or min(past) == max(past) else _deviation(past)
                if reason is None and scale == 0:
                    reason = CONSTANT
                if reason is None:
                    scaled = finite((value - _mean(past)) / scale, f"scaled {feature}")
            items.append((feature, scaled, reason))
        out.append(
            NormalisedState(
                state.session,
                state.as_of,
                tuple(items),
                state.digest,
                state.config_digest,
                state.returns_definition,
                rule,
                state.data_label,
                state.market_entity,
            )
        )
    return tuple(out)
