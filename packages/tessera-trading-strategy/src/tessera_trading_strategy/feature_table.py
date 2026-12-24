"""The feature table: the point-in-time panel as the rows the forecasters train on.

The panel is ``tessera-trading-panel``'s and the forecasters are ``tessera-trading-forecast``'s.
For each decision session, every universe member with enough history becomes one ``FeatureRow``:
the 20 ``PRICE_FEATURES`` from what was knowable at that session's decision time, and the panel's
label with the time it became usable (``Label.available_at``).

**History.** A name's sessions are those with a total return: a priced session with an earlier
one before it. The latest ``FEATURE_HISTORY`` of them are used, so a halt shortens nothing and
the return after it spans it, as in the panel. Features need that day's own volume, which only
the ``provisional_all`` replay policy has at the decision time; the other policies are refused.

**Nothing is dropped silently.** A member without a row is in ``insufficient_history`` or, when
its data could not be used, in ``refused``. A row without a label is explained by
``label_exclusions`` or by its session being in ``labels_pending``.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from tessera_trading_forecast.baselines import FEATURE_HISTORY, FeatureRow, price_features
from tessera_trading_panel import (
    BetaRule,
    FinalReturn,
    Label,
    Panel,
    PanelRefused,
    SessionView,
    UniverseRule,
    build_labels,
    session_return,
    universe_at,
)
from tessera_trading_panel.labels import Exclusion
from tessera_trading_panel.returns_view import replay_fields
from tessera_trading_panel.universe import rule_for

from .errors import StrategyError

INSUFFICIENT_HISTORY = "insufficient_history"
FEATURE_POLICY_UNSUPPORTED = "feature_policy_unsupported"
TIME_NOT_WHOLE_SECONDS = "time_not_whole_seconds"
# Codes of a ``refused`` member, beside the ones the panel's returns carry.
FEATURE_INPUT_MISSING = "feature_input_missing"
PRICE_INVALID = "price_invalid"

FEATURE_POLICY = "provisional_all"
_PENDING = ("label_window_open", "label_events_unsettled")


@dataclass(frozen=True)
class ShortHistory:
    """A universe member with fewer than ``needed`` sessions of history at ``session``."""

    session: str
    entity: str
    sessions: int
    needed: int = FEATURE_HISTORY
    code: str = INSUFFICIENT_HISTORY


@dataclass(frozen=True)
class FeatureTable:
    """``rows`` by as-of time, then instrument. The lists have the same order."""

    rows: tuple[FeatureRow, ...]
    insufficient_history: tuple[ShortHistory, ...]
    refused: tuple[Exclusion, ...]  # members whose data in the window cannot be used
    label_exclusions: tuple[Exclusion, ...]  # the panel's own, for every universe member
    labels_pending: tuple[str, ...]  # sessions whose labels the panel cannot know yet


def fixed_utc(moment: datetime, name: str = "time") -> str:
    """``YYYY-MM-DDTHH:MM:SSZ``. The forecast package compares times as text,
    so every one has this width.

    A fraction of a second is refused: rounding could put a label before a decision it follows.
    """
    if moment.utcoffset() is None or moment.microsecond:
        raise StrategyError(
            TIME_NOT_WHOLE_SECONDS, f"{name} {moment.isoformat()} is not a whole UTC second"
        )
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class _Day:
    """One name's inputs on one session."""

    total_return: float
    dollar_volume: float
    span: float


def _read_day(view: SessionView, entity: str, session: str) -> _Day | PanelRefused | None:
    """``None`` when the session is not in the name's history."""
    try:
        found = session_return(view, entity, session)
        if found is None:
            return None
        names = ("high", "low", "close", replay_fields(view.replay_policy).volume)
        values = {name: view.number(entity, name, session) for name in names}
    except PanelRefused as error:
        if error.code == "returns_package_absent":
            raise
        return error
    missing = [name for name in names if values[name] is None]
    if missing:
        return PanelRefused(FEATURE_INPUT_MISSING, f"{session} has no {', '.join(missing)}")
    high, low, close, volume = (values[name] for name in names)
    if not 0 < low <= close <= high or volume < 0:
        return PanelRefused(
            PRICE_INVALID, f"{session}: not 0 < low <= close <= high with a volume of 0 or more"
        )
    return _Day(found.value, close * volume, (high - low) / close)


class _History:
    """Each name's days as of the latest view, recomputed only where a new release reaches.

    A day's inputs depend on rows dated that day or earlier, so a release dated *d* makes every
    held day from *d* on stale and no other.
    """

    def __init__(self, panel: Panel) -> None:
        fields = replay_fields(panel.replay_policy)
        read = {"high", "low", "close", *vars(fields).values()}
        self._releases = sorted(
            (row for row in panel.rows if row.field in read), key=lambda row: row.known
        )
        self._applied = 0
        self._days: dict[str, dict[str, _Day | PanelRefused | None]] = {}

    def advance(self, view: SessionView) -> None:
        """Forget what the releases since the previous view changed. Views only move forward."""
        stale: dict[str, str] = {}
        while (
            self._applied < len(self._releases)
            and self._releases[self._applied].known <= view.decision_time
        ):
            row = self._releases[self._applied]
            day = row.event_time[:10]
            stale[row.entity] = min(day, stale.get(row.entity, day))
            self._applied += 1
        for entity, first in stale.items():
            held = self._days.get(entity, {})
            for session in [session for session in held if session >= first]:
                del held[session]

    def latest(self, view: SessionView, entity: str) -> list[_Day | PanelRefused]:
        """Up to ``FEATURE_HISTORY`` of the name's latest days, oldest first."""
        held = self._days.setdefault(entity, {})
        out: list[_Day | PanelRefused] = []
        for stamp in reversed(view.stamps):
            if stamp.session not in held:
                held[stamp.session] = _read_day(view, entity, stamp.session)
            day = held[stamp.session]
            if day is not None:
                out.append(day)
                if len(out) == FEATURE_HISTORY:
                    break
        out.reverse()
        return out


def build_feature_table(
    panel: Panel,
    sessions: Iterable[str] | None = None,
    *,
    universe_rule: UniverseRule | None = None,
    beta_rule: BetaRule | None = None,
    final_returns: Iterable[FinalReturn] = (),
) -> FeatureTable:
    """The feature rows of ``sessions`` (default: every session) and who has none, and why.

    A row may carry a label that was not yet known at a later decision: select with the
    forecast package's ``training_rows``, never by the presence of a label.
    """
    if panel.replay_policy != FEATURE_POLICY:
        raise StrategyError(
            FEATURE_POLICY_UNSUPPORTED,
            f"{panel.replay_policy} has no same-day volume at the decision time; price features "
            f"need a {FEATURE_POLICY} panel",
        )
    rule = rule_for(panel, universe_rule)
    finals = tuple(final_returns)
    history = _History(panel)
    rows: list[FeatureRow] = []
    short: list[ShortHistory] = []
    refused: list[Exclusion] = []
    excluded: list[Exclusion] = []
    pending: list[str] = []
    for view in panel.sweep(panel.sessions if sessions is None else sessions):
        session = view.session
        history.advance(view)
        labels: dict[str, Label] = {}
        try:
            found = build_labels(
                panel, session, universe_rule=rule, beta_rule=beta_rule, final_returns=finals
            )
        except PanelRefused as error:
            if error.code not in _PENDING:
                raise
            pending.append(session)
        else:
            labels = {label.entity: label for label in found.labels}
            excluded.extend(found.exclusions)
        as_of = fixed_utc(view.decision_time, f"the decision time of {session}")
        for entity in sorted(universe_at(view, rule).names):
            days = history.latest(view, entity)
            if len(days) < FEATURE_HISTORY:
                short.append(ShortHistory(session, entity, len(days)))
                continue
            problem = next((day for day in days if isinstance(day, PanelRefused)), None)
            if problem is not None:
                refused.append(Exclusion(session, entity, problem.code, problem.detail))
                continue
            label = labels.get(entity)
            rows.append(
                FeatureRow(
                    as_of=as_of,
                    instrument=entity,
                    features=price_features(
                        [day.total_return for day in days],
                        [day.dollar_volume for day in days],
                        [day.span for day in days],
                    ),
                    label=None if label is None else label.value,
                    label_known_at=None
                    if label is None
                    else fixed_utc(label.available_at, f"available_at of {entity} {session}"),
                )
            )
    return FeatureTable(tuple(rows), tuple(short), tuple(refused), tuple(excluded), tuple(pending))
