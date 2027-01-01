"""Which promotion gates the latest paper season's contestants pass, by what is on record.

Read-only. Every gate reads one recorded source, and a gate without a record is ``not_recorded``,
which is not a pass. Neither is a monitor result that observed nothing, that does not say how much
it observed, or that was recorded before a later session was scored. A contestant is ``eligible``
only when every gate passed, the module runs with a locked plan and no later season could exist
unseen. Eligible is a statement about the paper record: nothing here promotes or approves anything,
and live execution stays disabled.

No value of the locked plan is returned, only whether one is in force, as in the summary.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from tessera_control.trading_plugins import module_instance_config
from tessera_trading import TradingModuleConfig
from tessera_trading.risk_regime import _breached, _number, latest_season
from tessera_trading.safety import LiveExecutionOut, Mode
from tessera_trading.summary import PostureOut, _utc, posture

MAX_CONTESTANTS = 25  # contestants listed; every one is assessed and counted
_ORDER = ("eligible", "not_determined", "blocked")

Status = Literal["eligible", "blocked", "not_determined"]
GateName = Literal[
    "primary_comparison",
    "coverage",
    "scored_sessions",
    "drawdown",
    "stop_monitors",
    "planned_test",
]
GateState = Literal["passed", "failed", "not_recorded", "not_determined"]


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TradingPostureOut(_Out):
    """``data_only`` and ``paper`` are read from the module's approved config, never assumed."""

    state: Literal["data_only", "paper", "not_determined"]
    plan: Literal["locked", "none", "no_trading_extension", "unreadable"]
    execution: Literal["paper_only"] = "paper_only"
    detail: str


class LiveApprovalOut(_Out):
    state: Literal["none"] = "none"
    detail: str = "Live execution is disabled; no live approval exists."


class ReasonOut(_Out):
    """``blocks``: this stops promotion. ``unknown``: this cannot be determined."""

    effect: Literal["blocks", "unknown"]
    code: str
    detail: str


class PromotionOut(_Out):
    state: Status
    reasons: list[ReasonOut]


class GateOut(_Out):
    """``value`` is what was recorded and ``required`` what it is held against, where the gate has
    numbers: the covered share of sessions, the scored sessions, or the drawdown and its cap.
    ``recorded_at`` is when the ledger recorded the monitor result that the gate was read from."""

    gate: GateName
    state: GateState
    detail: str
    value: float | None = None
    required: float | None = None
    recorded_at: str | None = None


class ContestantOut(_Out):
    contestant_id: str
    label: str
    state: Status
    scored_days: int
    non_void_days: int
    gates: list[GateOut]


class PaperSeasonOut(_Out):
    state: Literal[
        "ok", "no_paper_runs", "data_not_configured", "config_invalid", "not_installed", "refused"
    ]
    problem: str | None = None  # the ledger's refusal code, or the missing package
    season_id: str | None = None
    last_recorded_at: str | None = None
    unreadable_seasons: int = 0  # any of them could be later than the one shown
    truncated: bool = False
    promotable: bool | None = None  # whether the gate card names a primary comparison
    scheduled_days: int | None = None
    scored_days: int | None = None
    void_days: int | None = None
    contestants_total: int | None = None
    contestants_eligible: int | None = None
    contestants_blocked: int | None = None
    contestants_not_determined: int | None = None
    contestants_truncated: bool = False
    contestants: list[ContestantOut] = []


class PromotionReadinessOut(_Out):
    mode: Mode
    live_execution: LiveExecutionOut
    generated_at: str
    posture: TradingPostureOut
    live_approval: LiveApprovalOut
    promotion: PromotionOut
    latest_paper_season: PaperSeasonOut


# -- posture -------------------------------------------------------------------------------


def _configured_mode(database_path: Any) -> str | None:
    """``data_only``, ``plan`` or None when the config is missing, unreadable or not valid."""
    try:
        config = module_instance_config(database_path)
        if config is None:
            return None
        checked = TradingModuleConfig.model_validate(dict(config))
    except (sqlite3.Error, ValidationError):
        return None
    return checked.mode or "plan"


def _posture(database_path: Any, plan: PostureOut) -> TradingPostureOut:
    configured = _configured_mode(database_path)
    if configured == "data_only" and plan.plan == "none":
        state, detail = "data_only", "The module runs data only: no Trading plan is locked."
    elif configured == "plan" and plan.plan == "locked":
        state, detail = "paper", "The module runs on paper with a locked Trading plan."
    else:
        state = "not_determined"
        detail = {
            "unreadable": "The module's locked plan cannot be read, so its mode is not determined.",
            "no_trading_extension": "The module's locked plan has no Trading part.",
        }.get(plan.plan, "The module's configuration does not say which mode it runs in.")
    return TradingPostureOut(state=state, plan=plan.plan, detail=detail)


def _posture_reasons(found: TradingPostureOut) -> list[ReasonOut]:
    if found.state == "paper":
        return []
    if found.state == "data_only":
        detail = "The module runs data only. Promotion needs a locked Trading plan."
        return [ReasonOut(effect="blocks", code="data_only", detail=detail)]
    code = {
        "unreadable": "plan_unreadable",
        "no_trading_extension": "plan_without_trading",
    }.get(found.plan, "mode_not_determined")
    effect = "blocks" if code == "plan_without_trading" else "unknown"
    return [ReasonOut(effect=effect, code=code, detail=found.detail)]


# -- gates ---------------------------------------------------------------------------------


def _primary_gate(card: Any, contestant: Mapping[str, Any], named: Sequence[str]) -> GateOut:
    """``named`` are the contestants that the card's primary comparison names."""
    ident = contestant["contestant_id"]
    if not card.promotable:
        state, detail = "failed", "The season's gate card names no primary comparison."
    elif not named:
        state = "not_determined"
        detail = "The primary comparison of the gate card matches no contestant."
    elif ident not in named:
        state, detail = "failed", "Another contestant is the season's primary comparison."
    elif len(named) > 1:
        state = "not_determined"
        detail = "More than one contestant has the name of the primary comparison."
    else:
        state, detail = "passed", "This is the season's primary comparison."
    return GateOut(gate="primary_comparison", state=state, detail=detail)


def _coverage_gate(found: Mapping[str, Any]) -> GateOut:
    needed = float(found["min_days"])
    if not found["non_void_days"]:
        detail = "No session that counts has passed its cutoff yet."
        return GateOut(gate="coverage", state="not_recorded", detail=detail, required=needed)
    counts = found["counts"]
    return GateOut(
        gate="coverage",
        state="passed" if found["eligible"] else "failed",
        detail=f"{counts['covered']} of {found['non_void_days']} sessions covered "
        f"at least {found['min_coverage']:.0%} of the universe.",
        value=found["covered_share"],
        required=needed,
    )


def _scored_gate(scored: int, card: Any) -> GateOut:
    first = card.look_sizes[0]
    return GateOut(
        gate="scored_sessions",
        state="passed" if scored >= first else "failed",
        detail=f"{scored} scored; the first planned look needs {first}.",
        value=scored,
        required=first,
    )


def _latest(rows: Sequence[Mapping[str, Any]], monitor: str) -> Mapping[str, Any] | None:
    return next((row for row in reversed(rows) if row.get("monitor") == monitor), None)


def _observations(row: Mapping[str, Any]) -> int | None:
    """How much the monitor looked at, or None when the record does not give a count."""
    count = row.get("observations")
    return count if type(count) is int and count >= 0 else None


def _outdated(row: Mapping[str, Any], days: Sequence[int]) -> str | None:
    """Why the result does not cover the season as scored. ``days`` has the ledger sequence number
    of each scored session. That order is part of the hash chain, so no clock is compared."""
    later = sum(seq > row["seq"] for seq in days)
    if not later:
        return None
    sessions = "1 session was" if later == 1 else f"{later} sessions were"
    return f"{sessions} scored after the latest result was recorded, so it does not cover them."


def _drawdown_gate(rows: Sequence[Mapping[str, Any]], days: Sequence[int]) -> GateOut:
    row = _latest(rows, "fast_triggers")
    if row is None:
        detail = "No drawdown check is recorded for this contestant."
        return GateOut(gate="drawdown", state="not_recorded", detail=detail)
    seen, cap = _number(row.get("drawdown")), _number(row.get("max_drawdown"))
    headroom = None if seen is None or cap is None else cap - seen
    count = _observations(row)
    if _breached(row, headroom):
        state, detail = "failed", "The latest check reached its drawdown cap."
    elif seen is None:
        state, detail = "not_recorded", "The latest check gave no drawdown."
    elif count is None:
        state = "not_determined"
        detail = "The latest check does not say how many equity values it looked at."
    elif count < 2:  # a drawdown is a fall from one value to a later one
        state, seen = "not_recorded", None
        detail = "The latest check had fewer than two equity values, so it observed no drawdown."
    elif cap is None:
        state, detail = "not_determined", "The latest check gave no usable drawdown cap."
    elif (outdated := _outdated(row, days)) is not None:
        state, detail = "not_determined", outdated
    else:
        state = "passed"
        detail = f"The latest check was below its drawdown cap, over {count} equity values."
    return GateOut(
        gate="drawdown",
        state=state,
        detail=detail,
        value=seen,
        required=cap,
        recorded_at=row["recorded_at"],
    )


def _alarm(rows: Sequence[Mapping[str, Any]]) -> tuple[Mapping[str, Any], str] | None:
    """The record that stopped the contestant or asked for its rollback. A stop and a rollback
    alarm stay on; the fast triggers are judged by their latest check, as the drawdown is."""
    for row in reversed(rows):
        if row.get("monitor") == "stop_monitor" and row.get("decision") == "stop":
            return row, "The stop monitor stopped this contestant."
        if row.get("monitor") == "rollback_detector" and row.get("action") == "rollback":
            return row, "The rollback detector raised an alarm."
    row = _latest(rows, "fast_triggers")
    if row is not None and (row.get("fired") or row.get("action") == "rollback"):
        return row, "The latest fast-trigger check asked for a rollback."
    return None


def _stop_gate(
    rows: Sequence[Mapping[str, Any]], unassigned_alarm: bool, days: Sequence[int]
) -> GateOut:
    alarm, row = _alarm(rows), _latest(rows, "stop_monitor")
    if alarm is not None:
        (row, detail), state = alarm, "failed"
    elif unassigned_alarm:
        state, row = "not_determined", None
        detail = "A recorded stop or rollback alarm names no contestant of this season."
    elif row is None:
        state, detail = "not_recorded", "No stop-monitor result is recorded for this contestant."
    elif row.get("decision") != "continue":
        state, detail = "not_determined", "The stop monitor's latest result is not recognised."
    elif (count := _observations(row)) is None:
        state = "not_determined"
        detail = "The stop monitor's latest result does not say how many sessions it observed."
    elif count == 0:
        state, detail = "not_recorded", "The stop monitor's latest result observed no session."
    elif (outdated := _outdated(row, days)) is not None:
        state, detail = "not_determined", outdated
    else:
        state = "passed"
        detail = f"The stop monitor's latest result is to continue. Observations: {count}."
    recorded = None if row is None else row["recorded_at"]
    return GateOut(gate="stop_monitors", state=state, detail=detail, recorded_at=recorded)


def _test_gate(
    rows: Sequence[Mapping[str, Any]], card: Any, card_digest: str, days: Sequence[int]
) -> GateOut:
    """The card's planned test. Only a result under this season's own card counts, and the test
    cannot decide before the card's first look."""
    row = _latest([r for r in rows if r.get("gate_card_digest") == card_digest], "planned_test")
    if row is None:
        detail = "No planned-test result under this gate card is recorded for this contestant."
        return GateOut(gate="planned_test", state="not_recorded", detail=detail)
    state, detail = {
        "reject": ("passed", "The planned test favoured the contestant over its comparator."),
        "continue": ("failed", "The planned test has not reached a decision."),
        "accept_null": ("failed", "The planned test ended without favouring the contestant."),
    }.get(
        str(row.get("decision")),
        ("not_determined", "The planned test's latest result is not recognised."),
    )
    if state == "passed":
        count, first = _observations(row), card.look_sizes[0]
        if count is None or count < first:
            state = "not_determined"
            detail = f"The planned test's latest result does not show the {first} observations "
            detail += "that its first look needs."
        elif (outdated := _outdated(row, days)) is not None:
            state, detail = "not_determined", outdated
    return GateOut(gate="planned_test", state=state, detail=detail, recorded_at=row["recorded_at"])


def _status(states: Sequence[str]) -> Status:
    if "failed" in states:
        return "blocked"
    return "eligible" if all(state == "passed" for state in states) else "not_determined"


# -- the season ----------------------------------------------------------------------------


def _season(ledger: Any) -> dict[str, Any]:
    ledger.verify_chain()
    return season_gates(ledger)


def season_gates(ledger: Any) -> dict[str, Any]:
    """The gates of every contestant, in the order they joined. The caller has verified the
    ledger's hash chain."""
    from tessera_trading_tournament.eligibility import assess_eligibility

    card, card_digest = ledger.gate_card, ledger.gate_card_digest
    contestants = ledger.rows("contestants")
    scores = ledger.rows("daily_scores")  # one row a contestant and day
    scored = Counter(row["contestant_id"] for row in scores)
    days = list({row["trading_date"]: row["seq"] for row in scores}.values())
    rows: dict[Any, list[dict[str, Any]]] = {row["contestant_id"]: [] for row in contestants}
    unassigned: list[dict[str, Any]] = []
    for row in ledger.rows("interventions"):  # in recorded order
        rows.get(row.get("contestant_id"), unassigned).append(row)
    unassigned_alarm = _alarm(unassigned) is not None
    named = [
        row["contestant_id"]
        for row in contestants
        if card.primary_comparison in (row["contestant_id"], row["label"])
    ]
    found = []
    for contestant in contestants:
        ident = contestant["contestant_id"]
        eligibility = assess_eligibility(ledger, ident)
        gates = [
            _primary_gate(card, contestant, named),
            _coverage_gate(eligibility),
            _scored_gate(scored[ident], card),
            _drawdown_gate(rows[ident], days),
            _stop_gate(rows[ident], unassigned_alarm, days),
            _test_gate(rows[ident], card, card_digest, days),
        ]
        found.append(
            ContestantOut(
                contestant_id=ident,
                label=contestant["label"],
                state=_status([gate.state for gate in gates]),
                scored_days=scored[ident],
                non_void_days=eligibility["non_void_days"],
                gates=gates,
            )
        )
    return {
        "promotable": card.promotable,
        "scheduled_days": len(ledger.schedule),
        "scored_days": len(days),
        "void_days": len(ledger.rows("void_days")),
        "contestants": found,
    }


_NO_SEASON = {
    "no_paper_runs": ("blocks", "No paper season has started, so there is nothing to promote."),
    "data_not_configured": (
        "blocks",
        "Research data is not configured, so there is no paper record.",
    ),
    "config_invalid": ("unknown", "The research-data configuration cannot be used."),
    "not_installed": ("unknown", "A package that reads the paper record is not installed."),
    "refused": ("unknown", "The paper record was refused, so nothing in it is used."),
}


def _record_reasons(
    state: str, about: Mapping[str, Any], season: Mapping[str, Any]
) -> list[ReasonOut]:
    """Why no contestant of the record can be eligible, whatever its own gates say."""
    if state != "ok":
        effect, detail = _NO_SEASON[state]
        return [ReasonOut(effect=effect, code=state, detail=detail)]
    found = []
    if not season["promotable"]:
        detail = "The season's gate card names no primary comparison, so it promotes nothing."
        found.append(ReasonOut(effect="blocks", code="season_not_promotable", detail=detail))
    if not season["contestants"]:
        detail = "The season has no contestants."
        found.append(ReasonOut(effect="blocks", code="no_contestants", detail=detail))
    if about["unreadable_seasons"] or about["truncated"]:
        detail = "Some paper seasons were not read, and one of them could be newer."
        found.append(ReasonOut(effect="unknown", code="newer_season_possible", detail=detail))
    return found


def _contestant_reasons(contestants: Sequence[ContestantOut]) -> list[ReasonOut]:
    states = {contestant.state for contestant in contestants}
    if not states or "eligible" in states:
        return []
    if states == {"blocked"}:
        detail = "Every contestant fails at least one gate."
        return [ReasonOut(effect="blocks", code="every_contestant_blocked", detail=detail)]
    detail = "No contestant passes every gate, and for some a gate has no usable record."
    return [ReasonOut(effect="unknown", code="gates_not_determined", detail=detail)]


def _overall(reasons: Sequence[ReasonOut]) -> Status:
    effects = {reason.effect for reason in reasons}
    if "blocks" in effects:
        return "blocked"
    return "not_determined" if effects else "eligible"


def assess(
    found: TradingPostureOut, state: str, about: Mapping[str, Any], season: Mapping[str, Any]
) -> tuple[list[ReasonOut], list[ContestantOut], list[ReasonOut]]:
    """``(reasons, contestants, shared)`` from the answer of :func:`latest_season` and
    :func:`season_gates`. ``shared`` are the reasons among ``reasons`` that hold for every
    contestant, whatever its own gates say. The contestants keep their order."""
    contestants = list(season.get("contestants", []))
    shared = _posture_reasons(found) + _record_reasons(state, about, season)
    if shared:  # the gates alone do not make a contestant eligible
        cap = _overall(shared)
        contestants = [
            c.model_copy(update={"state": cap}) if c.state == "eligible" else c for c in contestants
        ]
    return shared + _contestant_reasons(contestants), contestants, shared


def promotion_readiness(
    store: Any, *, mode: Mode = "paper", now: datetime | None = None
) -> PromotionReadinessOut:
    """The whole answer. It is the same for every reader: it holds no value of the locked plan."""
    found = _posture(store.database_path, posture(store.database_path))
    state, about, season = latest_season(store, _season)
    reasons, contestants, _shared = assess(found, state, about, season)
    season.pop("contestants", None)
    if state == "ok":
        counts = Counter(contestant.state for contestant in contestants)
        season |= {"contestants_total": len(contestants)}
        season |= {f"contestants_{name}": counts[name] for name in _ORDER}
    contestants.sort(key=lambda c: _ORDER.index(c.state))  # stable: then as registered
    return PromotionReadinessOut(
        mode=mode,
        live_execution=LiveExecutionOut(),
        generated_at=_utc(now or datetime.now(UTC)),
        posture=found,
        live_approval=LiveApprovalOut(),
        promotion=PromotionOut(state=_overall(reasons), reasons=reasons),
        latest_paper_season=PaperSeasonOut(
            state=state,
            **about,
            **season,
            contestants_truncated=len(contestants) > MAX_CONTESTANTS,
            contestants=contestants[:MAX_CONTESTANTS],
        ),
    )
