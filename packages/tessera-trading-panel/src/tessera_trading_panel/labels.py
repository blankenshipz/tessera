"""The beta-residual one-session label, its truth snapshot and its freeze rule.

For a decision at session *t* the label's window runs from the **next open** to the open after
it, ``open(t+1) -> open(t+2)``: one session's holding, starting at the first price a decision at
*t* could trade at. Then::

    label = total_return - beta * benchmark_return

* ``total_return`` includes a split or dividend whose ex-date is *t+2*, the one ex-date the
  window crosses.
* ``benchmark_return`` is the return of *t*'s own universe at *t*'s weights over the same window.
  There is no sector term.
* ``beta`` is the slope of the name's daily total returns on that same basket's, over sessions
  up to *t*, read from the view at *t*'s decision time.

**Truth snapshot.** Prices are read as known at the close of the first trading day after the
window, *t+2*, and then frozen; :func:`label_correction` reports a later vendor correction beside
the frozen label and never changes it. Under ``strict_settled`` the ex-date's events are not
knowable then, so they are read 90 days after it and the label becomes available only then.

**Freeze.** A label is ``settled`` once ``t + 90 days <= as_of``. Before that it is
``provisional`` and is frozen only when the corporate-action audit
(``tessera_trading_historicaldata.integrity``) is clean on everything its value was computed
from: a split the vendor has not entered yet looks like a -50 % return, and it reaches other
names' labels through the basket. The label records those reads. They are the name's own window
(``label_provisional_not_clean``), the window of every member in its benchmark
(``audit_benchmark_not_clean``), and every return, its own and the basket's, on the days its beta
was fitted to (``audit_beta_not_clean``). A finding on any other day does not block it.

That audit must have read no row that became known after the label's snapshot
(``audit_after_snapshot``). A split entered ten days later makes an audit run then clean, but the
label was computed without it and is still wrong.

**Delisting.** A name whose last session is *t+1* has no exit open. Its return runs to its last
close and is compounded with the ``FinalReturn`` the caller supplies under the plan's delisting
policy. Without one it is excluded and listed, never dropped silently.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from ._common import (
    PanelRefused,
    check_day,
    digest,
    finite,
    parse_moment,
    parse_utc,
    positive_int,
    utc_text,
)
from .panel import Panel, SessionView
from .returns_view import EVENT_SETTLE, events_on, session_return, total_return
from .universe import Universe, UniverseRule, rule_for, universe_at

LABEL_VERSION = "tessera-trading-label-v1"
LABEL_SETTLE = timedelta(days=90)  # integrity.LABEL_SETTLE; a test keeps the two equal
NOT_CLEAN = "label_provisional_not_clean"  # the code integrity.LabelFreezeRefused carries
BENCHMARK_NOT_CLEAN = "audit_benchmark_not_clean"
BETA_NOT_CLEAN = "audit_beta_not_clean"
AFTER_SNAPSHOT = "audit_after_snapshot"
_LISTED = 5  # unclean name-days spelled out in a refusal


@dataclass(frozen=True)
class BetaRule:
    """The latest ``window`` one-session returns, looking back at most ``lookback`` sessions and
    needing ``min_observations``."""

    window: int = 60
    min_observations: int = 20
    lookback: int = 180

    def __post_init__(self) -> None:
        for name in ("window", "min_observations", "lookback"):
            positive_int(getattr(self, name), name)
        if not 2 <= self.min_observations <= self.window <= self.lookback:
            raise PanelRefused(
                "parameter_invalid", "needs 2 <= min_observations <= window <= lookback"
            )


@dataclass(frozen=True)
class FinalReturn:
    """What a holder at the last close (``last_session``) ended with, as a return on that close.
    It is fixed in advance by the plan's delisting policy; ``basis`` says which."""

    entity: str
    last_session: str
    value: float
    basis: str

    def __post_init__(self) -> None:
        check_day(self.last_session, "last_session")
        if finite(self.value, "final return") < -1:
            raise PanelRefused("final_return_invalid", "a final return is at least -1")


@dataclass(frozen=True)
class AuditReads:
    """Returns a label was computed from: every one of ``entities`` on every one of
    ``sessions``. Names read on the same sessions share one item, which keeps this small."""

    entities: tuple[str, ...]
    sessions: tuple[str, ...]

    def to_json(self) -> dict[str, list[str]]:
        return {"entities": list(self.entities), "sessions": list(self.sessions)}


def _audit_reads(sessions_by_entity: Mapping[str, tuple[str, ...]]) -> tuple[AuditReads, ...]:
    grouped: dict[tuple[str, ...], list[str]] = {}
    for entity in sorted(sessions_by_entity):
        grouped.setdefault(sessions_by_entity[entity], []).append(entity)
    return tuple(AuditReads(tuple(names), days) for days, names in grouped.items())


@dataclass(frozen=True)
class Label:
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
    audit_sessions: tuple[str, ...]
    final_return: float | None = None
    final_return_basis: str | None = None
    data_label: str | None = None
    benchmark_reads: tuple[AuditReads, ...] = ()  # the members in benchmark_return
    beta_reads: tuple[AuditReads, ...] = ()  # the name's and the basket's returns behind beta

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "version": LABEL_VERSION,
            "session": self.session,
            "entity": self.entity,
            "entry_session": self.entry_session,
            "exit_session": self.exit_session,
            "replay_policy": self.replay_policy,
            "snapshot_at": utc_text(self.snapshot_at),
            "available_at": utc_text(self.available_at),
            "total_return": self.total_return,
            "benchmark_return": self.benchmark_return,
            "benchmark_weight_covered": self.benchmark_weight_covered,
            "beta": self.beta,
            "value": self.value,
            "audit_sessions": list(self.audit_sessions),
        }
        for name in ("final_return", "final_return_basis", "data_label"):
            if getattr(self, name) is not None:
                out[name] = getattr(self, name)
        for name in ("benchmark_reads", "beta_reads"):
            if getattr(self, name):
                out[name] = [item.to_json() for item in getattr(self, name)]
        return out

    @property
    def digest(self) -> str:
        return digest(self.to_json())


@dataclass(frozen=True)
class Exclusion:
    """A universe member with no label, or a label that may not be frozen, and why."""

    session: str
    entity: str
    code: str
    detail: str

    def to_json(self) -> dict[str, str]:
        return {
            "session": self.session,
            "entity": self.entity,
            "code": self.code,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class LabelSet:
    session: str
    labels: tuple[Label, ...]
    exclusions: tuple[Exclusion, ...]


# -- building ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Beta:
    value: float
    reads: tuple[AuditReads, ...]  # its own and every basket member's returns on its days


def trailing_betas(
    view: SessionView, universe: Universe, rule: BetaRule
) -> dict[str, Beta | PanelRefused]:
    """Each member's beta to the universe basket, from the view's sessions only. Returns that
    span a halt, are refused, or whose events have not settled are not observations."""
    returns: dict[str, dict[str, float]] = {}
    for stamp in reversed(view.stamps[-rule.lookback :]):
        found: dict[str, float] = {}
        for entity in universe.names:
            try:
                item = session_return(view, entity, stamp.session)
            except PanelRefused as error:
                if error.code == "returns_package_absent":
                    raise
                continue
            if item is not None and item.adjacent and item.events_settled:
                found[entity] = item.value
        if found:
            returns[stamp.session] = found
        if len(returns) == rule.window:
            break
    basket = {day: _basket(found, universe)[0] for day, found in returns.items()}
    reads: dict[tuple[str, ...], tuple[AuditReads, ...]] = {}  # most names share their days
    out: dict[str, Beta | PanelRefused] = {}
    for entity in universe.names:
        days = tuple(sorted(day for day, found in returns.items() if entity in found))
        if len(days) < rule.min_observations:
            out[entity] = PanelRefused(
                "beta_history_short", f"{len(days)} returns, {rule.min_observations} needed"
            )
            continue
        ours, market = [returns[day][entity] for day in days], [basket[day] for day in days]
        mean_ours, mean_market = math.fsum(ours) / len(days), math.fsum(market) / len(days)
        variance = math.fsum((m - mean_market) ** 2 for m in market)
        if variance <= 0:
            out[entity] = PanelRefused("beta_undefined", "the benchmark did not move")
            continue
        joint = math.fsum(
            (r - mean_ours) * (m - mean_market) for r, m in zip(ours, market, strict=True)
        )
        if days not in reads:
            read = {n: tuple(day for day in days if n in returns[day]) for n in universe.names}
            reads[days] = _audit_reads({name: on for name, on in read.items() if on})
        out[entity] = Beta(joint / variance, reads[days])
    return out


def _basket(returns: Mapping[str, float], universe: Universe) -> tuple[float, float]:
    """The weighted return of the members that have one, and the weight they cover."""
    weights = universe.weights
    names = [name for name in universe.names if name in returns]
    covered = math.fsum(weights[name] for name in names)
    if not names or covered <= 0:
        raise PanelRefused("benchmark_undefined", "no member has a return")
    return math.fsum(weights[name] * returns[name] for name in names) / covered, covered


@dataclass(frozen=True)
class _Window:
    """Every member's return over one label window, or why it has none."""

    outcomes: dict[str, float | PanelRefused]
    used_final: frozenset[str]

    def basket(self, universe: Universe) -> tuple[float, float]:
        known = {e: r for e, r in self.outcomes.items() if not isinstance(r, PanelRefused)}
        return _basket(known, universe)

    def sessions(self, entity: str, session: str, entry: str, exit_: str) -> tuple[str, ...]:
        """The sessions the audit must clear for this member's return."""
        return (session, entry) if entity in self.used_final else (session, entry, exit_)

    def reads(self, session: str, entry: str, exit_: str) -> tuple[AuditReads, ...]:
        """What :meth:`basket` was computed from."""
        return _audit_reads(
            {
                entity: self.sessions(entity, session, entry, exit_)
                for entity, outcome in self.outcomes.items()
                if not isinstance(outcome, PanelRefused)
            }
        )


def _window(
    prices: SessionView,
    events: SessionView,
    universe: Universe,
    entry: str,
    exit_: str,
    finals: Mapping[str, FinalReturn],
) -> _Window:
    used: set[str] = set()

    def outcome(entity: str) -> float:
        bought = prices.number(entity, "open", entry)
        if bought is None:
            raise PanelRefused("entry_price_missing", f"no open on {entry}")
        sold = prices.number(entity, "open", exit_)
        final = finals.get(entity)
        if final is not None and final.last_session > entry:
            final = None  # it ended after this window's entry: not this window's concern
        if sold is not None:
            if final is not None:
                raise PanelRefused(
                    "final_return_mismatch", f"it still traded after {final.last_session}"
                )
            return total_return(bought, sold, events_on(events, entity, exit_))
        if final is None:
            raise PanelRefused(
                "exit_price_missing", f"no open on {exit_} and no final return: halted or delisted"
            )
        last = prices.number(entity, "close", entry)
        if final.last_session != entry or last is None:
            raise PanelRefused(
                "final_return_mismatch", f"it traded after {final.last_session}, its last session"
            )
        used.add(entity)
        return (1.0 + total_return(bought, last)) * (1.0 + final.value) - 1.0

    outcomes: dict[str, float | PanelRefused] = {}
    for entity in universe.names:
        try:
            outcomes[entity] = outcome(entity)
        except PanelRefused as error:
            if error.code == "returns_package_absent":
                raise
            outcomes[entity] = error
    return _Window(outcomes, frozenset(used))


def _finals(items: Iterable[FinalReturn]) -> dict[str, FinalReturn]:
    out: dict[str, FinalReturn] = {}
    for item in items:
        if out.setdefault(item.entity, item) != item:
            raise PanelRefused("final_return_repeated", f"{item.entity} has two final returns")
    return out


def build_labels(
    panel: Panel,
    session: str,
    *,
    universe_rule: UniverseRule | None = None,
    beta_rule: BetaRule | None = None,
    final_returns: Iterable[FinalReturn] = (),
) -> LabelSet:
    """Every universe member of ``session`` as a label or an exclusion, sorted by entity.

    Refuses ``label_window_open`` until the panel holds the window and its truth snapshot, and
    ``label_events_unsettled`` when ``strict_settled`` events settle after the panel's cut."""
    index = panel.index(session)
    if index + 2 >= len(panel.stamps):
        raise PanelRefused("label_window_open", f"the window of {session} is not in the panel")
    entry, exit_ = panel.stamps[index + 1].session, panel.stamps[index + 2]
    snapshot = exit_.decision_time
    available = snapshot
    if panel.replay_policy == "strict_settled":
        available = snapshot + EVENT_SETTLE
        if available > panel.as_of:
            raise PanelRefused(
                "label_events_unsettled",
                f"events on {exit_.session} settle at {utc_text(available)}, after the cut",
            )
    view = panel.view(session)
    universe = universe_at(view, rule_for(panel, universe_rule))
    if not universe.members:
        return LabelSet(session, (), ())
    prices = panel.view(exit_.session)
    events = prices if available == snapshot else panel.view(exit_.session, available)
    finals = _finals(final_returns)
    window = _window(prices, events, universe, entry, exit_.session, finals)
    betas = trailing_betas(view, universe, beta_rule or BetaRule())
    benchmark_reads = window.reads(session, entry, exit_.session)
    labels: list[Label] = []
    exclusions: list[Exclusion] = []
    for entity in sorted(universe.names):
        gained, beta = window.outcomes[entity], betas[entity]
        if isinstance(gained, PanelRefused):
            exclusions.append(Exclusion(session, entity, gained.code, gained.detail))
            continue
        if isinstance(beta, PanelRefused):
            exclusions.append(Exclusion(session, entity, beta.code, beta.detail))
            continue
        benchmark, covered = window.basket(universe)
        final = finals[entity] if entity in window.used_final else None
        labels.append(
            Label(
                session=session,
                entity=entity,
                entry_session=entry,
                exit_session=exit_.session,
                replay_policy=panel.replay_policy,
                snapshot_at=snapshot,
                available_at=available,
                total_return=gained,
                benchmark_return=benchmark,
                benchmark_weight_covered=covered,
                beta=beta.value,
                value=gained - beta.value * benchmark,
                audit_sessions=window.sessions(entity, session, entry, exit_.session),
                final_return=None if final is None else final.value,
                final_return_basis=None if final is None else final.basis,
                data_label=panel.label,
                benchmark_reads=benchmark_reads,
                beta_reads=beta.reads,
            )
        )
    return LabelSet(session, tuple(labels), tuple(exclusions))


# -- freezing ------------------------------------------------------------------------------


def label_status(session: str, as_of: str | datetime) -> str:
    """``settled`` once ``session + 90 days <= as_of``, else ``provisional``. The same rule as
    ``integrity.label_status``: the session counts from its 00:00 UTC date label."""
    start = parse_utc(f"{check_day(session)}T00:00:00Z")
    return "settled" if start + LABEL_SETTLE <= parse_moment(as_of) else "provisional"


class _Audit:
    """An integrity report's answers, indexed once: one freeze asks about many names and days."""

    def __init__(self, report: Any) -> None:
        if isinstance(report, Mapping):
            findings, clean = report.get("findings", ()), report.get("clean")
            self._through = report.get("known_through")
        else:
            findings, clean = getattr(report, "findings", ()), getattr(report, "clean", None)
            self._through = getattr(report, "known_through", None)
        self._found = {
            (item.get("lifecycle"), item.get("day"))
            if isinstance(item, Mapping)
            else (item.lifecycle, item.day)
            for item in findings
        }
        # JSON turns the pairs into lists; a report object holds a set of tuples.
        self._clean = {tuple(pair) for pair in clean} if isinstance(clean, list | tuple) else clean

    @classmethod
    def of(cls, report: Any) -> _Audit:
        return report if isinstance(report, cls) else cls(report)

    def is_clean(self, lifecycle: str, day: str) -> bool:
        if (lifecycle, day) in self._found:
            return False
        if self._clean is None:
            raise PanelRefused(
                "audit_clean_set_absent",
                "the report does not list the days it checked clean; pass the IntegrityReport or "
                "audit_to_json(report)",
            )
        return (lifecycle, day) in self._clean

    def require_seen_by(self, label: Label) -> None:
        """Refuse an audit that read a row the label could not have been computed from."""
        if self._through is None:
            raise PanelRefused(
                "audit_time_absent",
                "the report does not say when the rows it read became known; audit the days "
                "integrity.price_days gives for the label's snapshot",
            )
        through = parse_utc(self._through, "known_through")
        if through > label.snapshot_at:
            raise PanelRefused(
                AFTER_SNAPSHOT,
                f"{label.entity} {label.session}: the audit read rows known up to "
                f"{utc_text(through)}, after the label's snapshot at {utc_text(label.snapshot_at)}",
            )

    def require_clean(self, code: str, label: Label, reads: Iterable[AuditReads]) -> None:
        """Refuse with ``code`` unless every read is clean. No reads at all is a refusal too: a
        label that does not say what it was computed from cannot be checked."""
        reads = tuple(reads)
        unclean = [
            f"{entity} {day}"
            for item in reads
            for entity in item.entities
            for day in item.sessions
            if not self.is_clean(entity, day)
        ]
        if reads and not unclean:
            return
        shown = ", ".join(unclean[:_LISTED]) or "anything: the label does not record its reads"
        more = f" and {len(unclean) - _LISTED} more" if len(unclean) > _LISTED else ""
        raise PanelRefused(
            code, f"{label.entity} {label.session}: the audit is not clean on {shown}{more}"
        )


def audit_is_clean(report: Any, lifecycle: str, day: str) -> bool:
    """Whether an integrity report checked this name and day and found nothing.

    Reads an ``IntegrityReport``, or a mapping with its ``findings`` and ``clean`` keys
    (:func:`audit_to_json`). ``IntegrityReport.to_json()`` alone has only the *number* of clean
    rows: a day with no finding may simply not have been checked, so without ``clean`` this
    refuses with ``audit_clean_set_absent`` unless a finding already answers no."""
    return _Audit.of(report).is_clean(lifecycle, day)


def audit_to_json(report: Any) -> dict[str, Any]:
    """An ``IntegrityReport``'s JSON plus the ``clean`` keys the freeze rule needs."""
    return {**report.to_json(), "clean": [list(key) for key in sorted(report.clean)]}


@dataclass(frozen=True)
class FrozenLabel:
    label: Label
    status: str
    frozen_at: datetime

    def to_json(self) -> dict[str, Any]:
        return {
            "label": self.label.to_json(),
            "label_sha256": self.label.digest,
            "status": self.status,
            "frozen_at": utc_text(self.frozen_at),
        }

    @property
    def digest(self) -> str:
        return digest(self.to_json())


def _require_one_session(label: Label) -> None:
    """Refuse a label over several sessions: the rules here are those of the one-session window."""
    horizon = getattr(label, "horizon", 1)
    if horizon != 1:
        raise PanelRefused(
            "label_horizon_unsupported",
            f"{label.entity} {label.session} is a {horizon}-session label, not a one-session one",
        )


def freeze_label(label: Label, as_of: str | datetime, audit: Any = None) -> FrozenLabel:
    """Freeze one label at ``as_of``, or refuse.

    ``label_horizon_unsupported``: it is a label over several sessions. ``label_not_available``:
    its inputs were not all known yet. The rest apply only while it is
    provisional, the first that holds being reported. ``label_provisional_not_clean``: ``audit``
    is missing, or not clean for the name in its own window. ``audit_time_absent``: it does not say
    how late the rows it read were known. ``audit_after_snapshot``: later than the label's
    snapshot, so it may be clean only because of a correction the label lacks.
    ``audit_benchmark_not_clean``: not clean for a benchmark member in that window.
    ``audit_beta_not_clean``: not clean for a return its beta was fitted to. A settled label needs
    no audit here.

    **Settled is not the same as right.** The label still holds the rows known at its
    ``snapshot_at``, so a correction the vendor made later is not in it. Before using settled
    labels, do one of these:

    * Run :func:`label_correction` at a later ``as_of`` (the recommended default). It reports
      the label on the corrected rows; beta stays as it was fitted. Use this when ``adj_close``
      was not known at the snapshot: unchecked days are not excluded.
    * Or check ``is_clean`` in the audit of the rows known at the label's ``snapshot_at``, and
      drop a label unless every name and day among its reads (``audit_sessions``,
      ``benchmark_reads``, ``beta_reads``) is clean. ``row_exclusion`` alone does not exclude
      ``ca_unadjusted_drop`` or ``ca_basis_mixed`` days, and checking ``is_clean`` also drops
      genuine large moves. Do not use a later audit: once the vendor has corrected the row it is
      clean, and does not flag the stale one."""
    _require_one_session(label)
    moment = parse_moment(as_of)
    if moment < label.available_at:
        raise PanelRefused(
            "label_not_available",
            f"{label.entity} {label.session} is available at {utc_text(label.available_at)}",
        )
    status = label_status(label.session, moment)
    if status == "provisional":
        if audit is None:
            raise PanelRefused(NOT_CLEAN, "a provisional label needs the corporate-action audit")
        checked = _Audit.of(audit)
        checked.require_seen_by(label)
        own = AuditReads((label.entity,), label.audit_sessions)
        checked.require_clean(NOT_CLEAN, label, (own,))
        checked.require_clean(BENCHMARK_NOT_CLEAN, label, label.benchmark_reads)
        checked.require_clean(BETA_NOT_CLEAN, label, label.beta_reads)
    return FrozenLabel(label, status, moment)


_LISTED_REFUSALS = (
    NOT_CLEAN,
    BENCHMARK_NOT_CLEAN,
    BETA_NOT_CLEAN,
    AFTER_SNAPSHOT,
    "label_not_available",
)


def freeze_labels(
    labels: Iterable[Label], as_of: str | datetime, audit: Any = None
) -> tuple[tuple[FrozenLabel, ...], tuple[Exclusion, ...]]:
    """Freeze what may be frozen; the rest comes back with its refusal code. A report that
    cannot answer at all (``audit_clean_set_absent``, ``audit_time_absent``) is raised, not
    listed per label, and so is ``label_horizon_unsupported``."""
    indexed = None if audit is None else _Audit.of(audit)
    frozen: list[FrozenLabel] = []
    refused: list[Exclusion] = []
    for label in labels:
        try:
            frozen.append(freeze_label(label, as_of, indexed))
        except PanelRefused as error:
            if error.code not in _LISTED_REFUSALS:
                raise
            refused.append(Exclusion(label.session, label.entity, error.code, error.detail))
    return tuple(frozen), tuple(refused)


# -- corrections ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LabelCorrection:
    """What the label would be on the vendor's later rows. The frozen label stands."""

    session: str
    entity: str
    frozen_sha256: str
    as_of: datetime
    frozen_value: float
    revised_value: float | None = None
    revised_total_return: float | None = None
    revised_benchmark_return: float | None = None
    refusal: str | None = None  # why the later rows no longer give a label
    data_label: str | None = None

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "session": self.session,
            "entity": self.entity,
            "frozen_sha256": self.frozen_sha256,
            "as_of": utc_text(self.as_of),
            "frozen_value": self.frozen_value,
        }
        for name in (
            "revised_value",
            "revised_total_return",
            "revised_benchmark_return",
            "refusal",
            "data_label",
        ):
            if getattr(self, name) is not None:
                out[name] = getattr(self, name)
        return out


def label_correction(
    frozen: FrozenLabel,
    panel: Panel,
    as_of: str | datetime,
    *,
    universe_rule: UniverseRule | None = None,
    final_returns: Iterable[FinalReturn] = (),
) -> LabelCorrection | None:
    """The same window recomputed on the rows known at ``as_of``, or ``None`` when the label is
    unchanged. Beta, universe and weights were fixed at the decision and stay so. Pass the rule
    and final returns the label was built with. A label over several sessions is refused
    (``label_horizon_unsupported``)."""
    _require_one_session(frozen.label)
    label, moment = frozen.label, parse_moment(as_of)
    if moment < label.available_at:
        raise PanelRefused("label_not_available", "as_of is before the label's own inputs")
    if panel.replay_policy != label.replay_policy:
        raise PanelRefused("replay_policy_mismatch", f"the label used {label.replay_policy}")
    universe = universe_at(panel.view(label.session), rule_for(panel, universe_rule))
    later = panel.view(label.exit_session, moment)
    window = _window(
        later, later, universe, label.entry_session, label.exit_session, _finals(final_returns)
    )
    if label.entity not in window.outcomes:
        raise PanelRefused("universe_mismatch", f"{label.entity} is not in this universe")
    gained = window.outcomes[label.entity]
    common = (label.session, label.entity, frozen.digest, moment, label.value)
    data_label = label.data_label or panel.label
    if isinstance(gained, PanelRefused):
        return LabelCorrection(*common, refusal=gained.code, data_label=data_label)
    benchmark, _ = window.basket(universe)
    if (gained, benchmark) == (label.total_return, label.benchmark_return):
        return None
    return LabelCorrection(
        *common,
        revised_value=gained - label.beta * benchmark,
        revised_total_return=gained,
        revised_benchmark_return=benchmark,
        data_label=data_label,
    )
