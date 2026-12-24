"""How much a recent window of market states overlaps the history before it.

A classifier learns to tell the recent sessions from the earlier ones by their state. Three numbers
come out of it:

* ``auc``: how well it separates them. 0.5 means they look alike, 1 that they do not overlap;
* ``ess_share``: the effective sample size of the history once it is weighted to look like the
  recent window, over weekly blocks, as a share of the sample;
* ``k_hat``: the tail index of those weights. When it is large, a few sessions carry the rest.

The arithmetic is the shift benchmark's own, so the numbers are identical on the same states.
``auc``, ``ess_share``, ``k_hat`` and the weights are what ``similarity_scores`` and
``choose_weighting`` of ``tessera_trading_shiftbench.contestants_d`` return. ``choose_weighting``
does not report the similarity weights' own diagnostics when its skip rule applies, so
``similarity_ess_share`` and ``similarity_k_hat`` are computed again here, with the same steps in
the same order: ``relative_ratios``, scaling to mean 1, ``tail_k_hat``, ``clip_weights`` and
``block_ess_share``. The scaling step is that module's private ``_mean_one``. Depending on it is
intentional: a copy here could drift, and the parity tests fail if it changes.

What this module adds is the choice of sessions and features when some values are missing, and the
report.

**Missing values are never imputed.** A feature that is unavailable on every compared session is
dropped. A session that lacks any of the remaining features is excluded. Both are listed.

**Only like is compared with like.** States of different definitions (``config_mismatch``) or data
labels (``label_mismatch``) are refused.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import Any

from tessera_trading_panel import canonical_bytes
from tessera_trading_shiftbench import contestants_d as shiftbench
from tessera_trading_shiftbench.contestants_basic import MATURITY_LAG, ShiftDay, ShiftPanel

from ._common import MarketStateRefused, digest, finite, peer_refusals, whole
from .state import MarketState, NormalisedState, check_alike, check_order

OVERLAP_VERSION = "tessera-trading-overlap-v1"
UNAVAILABLE = "unavailable"  # the reason of a missing value that was given without one


@dataclass(frozen=True)
class StateRow:
    """One session's state as an ordered vector. ``as_of`` is when it was built; ``reasons`` may
    say why a ``None`` is missing. ``definition_digest`` says how the values are defined: the
    configuration, the kind of returns, the market series, and whether and how they are normalised.
    Rows made by hand may leave it and ``data_label`` out, on every row or on none."""

    session: str
    as_of: str
    values: tuple[tuple[str, float | None], ...]
    reasons: tuple[tuple[str, str], ...] = ()
    definition_digest: str | None = None
    data_label: str | None = None

    @classmethod
    def of(cls, item: StateRow | MarketState | NormalisedState) -> StateRow:
        if isinstance(item, StateRow):
            return item
        return cls(
            item.session,
            item.as_of,
            tuple(item.values.items()),
            tuple(item.missing.items()),
            item.definition_digest,
            item.data_label,
        )


@dataclass(frozen=True)
class OverlapRule:
    """``recent_window`` and ``recency_decay`` (the decay of the fallback weights, per session)
    have no default: in the shift benchmark both are pre-registered. ``reference_sessions`` limits
    the history to that many sessions before the purge gap; ``None`` uses all of it.
    ``min_recent_sessions`` is the fewest recent sessions that must be usable; the default is half
    the window, rounded up."""

    recent_window: int
    recency_decay: float
    reference_sessions: int | None = None
    min_recent_sessions: int | None = None
    features: tuple[str, ...] | None = None  # None: all of the rows' features

    def __post_init__(self) -> None:
        whole(self.recent_window, "recent_window")
        with peer_refusals():
            decay = finite(self.recency_decay, "recency_decay")
        if not 0 < decay <= 1:
            raise MarketStateRefused("parameter_invalid", "recency_decay is in (0, 1]")
        if self.reference_sessions is not None:
            whole(self.reference_sessions, "reference_sessions", shiftbench.MIN_HISTORY)
        if self.min_recent_sessions is None:
            object.__setattr__(self, "min_recent_sessions", math.ceil(self.recent_window / 2))
        if whole(self.min_recent_sessions, "min_recent_sessions") > self.recent_window:
            raise MarketStateRefused(
                "parameter_invalid", "needs min_recent_sessions <= recent_window"
            )
        if self.features is not None:
            features = tuple(self.features)
            if not features or len(set(features)) != len(features):
                raise MarketStateRefused("parameter_invalid", "features are distinct names")
            object.__setattr__(self, "features", features)


@dataclass(frozen=True)
class FeatureAvailability:
    """Over the compared sessions, how many had the feature and why the others did not."""

    feature: str
    available: int
    unavailable: int
    reasons: tuple[tuple[str, int], ...]
    constant: bool  # one value on every session the classifier learned from

    def to_json(self) -> dict[str, Any]:
        return {**asdict(self), "reasons": dict(self.reasons)}


@dataclass(frozen=True)
class OverlapReport:
    """``auc``, ``ess_share``, ``k_hat``, ``weighting`` and ``weights`` are what the shift
    benchmark's ``similarity_scores`` and ``choose_weighting`` return. When its skip rule applies
    the weights are uniform, so ``ess_share`` is 1 and ``k_hat`` is ``None``; when a trust check
    fails they are recency weights and ``ess_share`` is theirs. ``similarity_ess_share`` and
    ``similarity_k_hat`` always describe the similarity weights, and are the ones to compare over
    time.

    ``session`` is the session asked for. When the last sessions are excluded it is later than
    ``last_used_session``, the latest one the numbers describe. The bounds are the first and last
    session the classifier learned from in each window."""

    session: str
    as_of: str
    last_used_session: str
    last_weighted_session: str
    reference_bounds: tuple[str, str]
    recent_bounds: tuple[str, str]
    definition_digest: str | None  # of every compared state; None when the rows gave none
    data_label: str | None  # likewise
    rule: OverlapRule
    reference_sessions: int  # used by the classifier as history
    purged_sessions: int  # between the two windows; weighted but not learned from
    recent_sessions: int
    features: tuple[str, ...]
    dropped_features: tuple[str, ...]
    excluded_sessions: tuple[tuple[str, tuple[str, ...]], ...]  # session, its missing features
    availability: tuple[FeatureAvailability, ...]
    auc: float
    ess_share: float
    k_hat: float | None
    similarity_ess_share: float
    similarity_k_hat: float
    weighting: str  # similarity, unweighted or recency
    skip_rule: bool  # the AUC is below the benchmark's threshold: no weighting
    ess_too_low: bool
    k_hat_too_high: bool
    thresholds: tuple[tuple[str, float], ...]  # the benchmark's, as applied here
    weights: tuple[tuple[str, float], ...]  # session, weight; mean 1

    @property
    def fallback(self) -> bool:
        """The similarity weights were wanted but fail a trust check."""
        return not self.skip_rule and (self.ess_too_low or self.k_hat_too_high)

    def to_json(self) -> dict[str, Any]:
        """An infinite ``k_hat`` is the text ``"inf"``, since JSON has no infinity."""
        return {
            **{name: getattr(self, name) for name in _PLAIN},
            "version": OVERLAP_VERSION,
            "reference_bounds": list(self.reference_bounds),
            "recent_bounds": list(self.recent_bounds),
            "rule": {**asdict(self.rule), "features": _listed(self.rule.features)},
            "features": list(self.features),
            "dropped_features": list(self.dropped_features),
            "excluded_sessions": [
                {"session": session, "missing": list(names)}
                for session, names in self.excluded_sessions
            ],
            "availability": [item.to_json() for item in self.availability],
            "k_hat": _json_number(self.k_hat),
            "similarity_k_hat": _json_number(self.similarity_k_hat),
            "fallback": self.fallback,
            "thresholds": dict(self.thresholds),
            "weights": [{"session": session, "weight": w} for session, w in self.weights],
        }

    def canonical_bytes(self) -> bytes:
        return canonical_bytes(self.to_json())

    @property
    def digest(self) -> str:
        return digest(self.to_json())


_PLAIN = (
    "session",
    "as_of",
    "last_used_session",
    "last_weighted_session",
    "definition_digest",
    "data_label",
    "reference_sessions",
    "purged_sessions",
    "recent_sessions",
    "auc",
    "ess_share",
    "similarity_ess_share",
    "weighting",
    "skip_rule",
    "ess_too_low",
    "k_hat_too_high",
)


def _listed(names: tuple[str, ...] | None) -> list[str] | None:
    return None if names is None else list(names)


def _json_number(value: float | None) -> float | str | None:
    return "inf" if value == math.inf else value


@dataclass(frozen=True)
class _Window:
    """The one field of the pre-registration that ``similarity_scores`` reads."""

    d_recent_window: int


def _columns(rows: list[StateRow], rule: OverlapRule) -> tuple[str, ...]:
    names = tuple(name for name, _ in rows[0].values)
    if not names or len(set(names)) != len(names):
        raise MarketStateRefused("state_malformed", "a state needs distinct feature names")
    for row in rows:
        if tuple(name for name, _ in row.values) != names:
            raise MarketStateRefused(
                "features_mismatch", f"{row.session} has other features than {rows[0].session}"
            )
    if rule.features is None:
        return names
    if unknown := [name for name in rule.features if name not in names]:
        raise MarketStateRefused("feature_unknown", f"the states have no {unknown[0]}")
    return rule.features


def compare_windows(
    states: Iterable[StateRow | MarketState | NormalisedState],
    rule: OverlapRule,
    *,
    session: str | None = None,
) -> OverlapReport:
    """The overlap at ``session`` (default: the last state) of the ``recent_window`` states that
    end there with the states before them. Later states are not read, not even for their order.

    ``states`` must be consecutive sessions, one state for each. A session that was never built
    cannot be detected here: it is not in ``excluded_sessions``, and the windows, the purge gap and
    the weekly blocks then span more time than their counts say. Excluded sessions are only those
    that were given and lack a feature.

    Between the windows lie the benchmark's purge sessions. They and the recent sessions are
    weighted too once their labels would be known, which leaves out the last two sessions.

    Excluding a session closes the gap it leaves: a weekly block is then five *usable* sessions,
    and the purge and maturity gaps cover at least as many sessions as without exclusions."""
    rows = [StateRow.of(item) for item in states]
    if session is not None:
        if all(row.session != session for row in rows):
            raise MarketStateRefused("session_unknown", f"there is no state of {session!r}")
        rows = [row for row in rows if row.session <= session]
    check_order(rows)
    if not rows:
        raise MarketStateRefused("overlap_history_short", "there are no states")
    split = max(0, len(rows) - rule.recent_window)
    if rule.reference_sessions is not None:
        first = max(0, split - shiftbench.PURGE_SESSIONS - rule.reference_sessions)
        rows, split = rows[first:], split - first
    recent_from = rows[split].session

    check_alike(rows)
    names = _columns(rows, rule)
    values = [dict(row.values) for row in rows]
    with peer_refusals():
        for row, found in zip(rows, values, strict=True):
            for name in names:
                if found[name] is not None:
                    finite(found[name], f"{name} of {row.session}")
    used = tuple(name for name in names if any(found[name] is not None for found in values))
    complete, excluded = [], []
    for row, found in zip(rows, values, strict=True):
        if absent := tuple(name for name in used if found[name] is None):
            excluded.append((row.session, absent))
        else:
            complete.append((row.session, tuple(found[name] for name in used)))
    recent = sum(day >= recent_from for day, _ in complete)
    history = len(complete) - recent - shiftbench.PURGE_SESSIONS
    if not used or recent < rule.min_recent_sessions or history < shiftbench.MIN_HISTORY:
        raise MarketStateRefused(
            "overlap_history_short",
            f"{max(0, history)} usable sessions before the purge gap and {recent} recent ones; "
            f"needs {shiftbench.MIN_HISTORY} and {rule.min_recent_sessions} "
            f"({len(excluded)} excluded for a missing feature)",
        )

    panel = ShiftPanel(
        arm="",
        days=tuple(
            ShiftDay(index, day, {}, state, {}, {}) for index, (day, state) in enumerate(complete)
        ),
        shifts=(),
        schedule=(),
        label="",
    )
    index = len(complete) - 1
    with peer_refusals():
        log_odds, auc = shiftbench.similarity_scores(panel, _Window(recent), index)
        for value in log_odds:
            finite(value, "a session's log odds")
        chosen = shiftbench.choose_weighting(log_odds, auc, rule.recency_decay)
        # The same steps as in choose_weighting, which does not report them under its skip rule.
        scaled = shiftbench._mean_one(shiftbench.relative_ratios(log_odds))
        share = shiftbench.block_ess_share(shiftbench.clip_weights(scaled))
        k_hat = shiftbench.tail_k_hat(scaled)

    availability = []
    for name in names:
        reasons = Counter(
            dict(row.reasons).get(name, UNAVAILABLE)
            for row, found in zip(rows, values, strict=True)
            if found[name] is None
        )
        learned = [*complete[:history], *complete[len(complete) - recent :]]
        seen = {state[used.index(name)] for _, state in learned} if name in used else set()
        missing = sum(reasons.values())
        availability.append(
            FeatureAvailability(
                name,
                len(rows) - missing,
                missing,
                tuple(sorted(reasons.items())),
                constant=len(seen) == 1,
            )
        )
    days = [day for day, _ in complete]
    weighted = days[: len(days) - MATURITY_LAG]
    return OverlapReport(
        session=rows[-1].session,
        as_of=rows[-1].as_of,
        last_used_session=days[-1],
        last_weighted_session=weighted[-1],
        reference_bounds=(days[0], days[history - 1]),
        recent_bounds=(days[-recent], days[-1]),
        definition_digest=rows[0].definition_digest,
        data_label=rows[0].data_label,
        rule=rule,
        reference_sessions=history,
        purged_sessions=shiftbench.PURGE_SESSIONS,
        recent_sessions=recent,
        features=used,
        dropped_features=tuple(name for name in names if name not in used),
        excluded_sessions=tuple(excluded),
        availability=tuple(availability),
        auc=auc,
        ess_share=chosen.ess_share,
        k_hat=chosen.k_hat,
        similarity_ess_share=share,
        similarity_k_hat=k_hat,
        weighting=chosen.kind,
        skip_rule=chosen.kind == shiftbench.UNWEIGHTED,
        ess_too_low=share < shiftbench.MIN_ESS_SHARE,
        k_hat_too_high=k_hat > shiftbench.MAX_K_HAT,
        thresholds=(
            ("skip_auc", shiftbench.SKIP_AUC),
            ("min_ess_share", shiftbench.MIN_ESS_SHARE),
            ("max_k_hat", shiftbench.MAX_K_HAT),
        ),
        weights=tuple(zip(weighted, chosen.weights, strict=True)),
    )
