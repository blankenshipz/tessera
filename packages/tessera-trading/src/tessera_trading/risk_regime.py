"""Risk guardrails in force on this instance, and what its paper record says about them.

Read-only. A limit is reported only where something on the instance sets it: the locked plan's
``portfolio`` targets are the only such source, and a locked plan is owner-only to read. Any other
limit is ``not_configured`` with a null value. Coverage and drawdown come from the latest recorded
paper season, whose hash chain is verified first. What was not recorded is null.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from tessera_control.store import Conflict
from tessera_control.trading_plugins import locked_plan_extension
from tessera_trading.inspection import (
    _missing,
    _read_kept_ledger,
    _Refused,
    _season_ids,
    _seasons_root,
)
from tessera_trading.safety import LiveExecutionOut, Mode
from tessera_trading.summary import KillSwitchOut, PostureOut, _utc, kill_switch, posture

_NO_REGIMES = (
    "Paper seasons record sessions, not market regimes, so coverage is counted in sessions."
)
_HEADROOM = (
    "The contestant with the least headroom, by each contestant's latest recorded check. Headroom "
    "is that check's cap less its drawdown; zero or less is a breach."
)


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LimitOut(_Out):
    """``value`` is a fraction of equity, and is null unless ``state`` is ``configured``."""

    state: Literal["configured", "not_configured", "owner_only", "unreadable"]
    value: float | None = None
    source: Literal["locked_plan"] | None = None


class GuardrailsOut(_Out):
    execution: Literal["paper_only"] = "paper_only"
    live_execution: LiveExecutionOut
    kill_switch: KillSwitchOut
    plan: Literal["locked", "none", "no_trading_extension", "unreadable"]
    drawdown_cap: LimitOut
    max_position_weight: LimitOut
    max_gross_exposure: LimitOut  # the plan's target gross exposure; the name is kept for clients
    max_net_exposure: LimitOut
    max_daily_turnover: LimitOut


class WalkForwardPlanOut(_Out):
    """The locked plan's walk-forward window. It is a plan, not evidence that a fold ran."""

    state: Literal["planned", "no_plan", "owner_only", "unreadable"]
    start: str | None = None
    end: str | None = None
    test_years: list[int] | None = None


class CoverageOut(_Out):
    """Sessions of the season. ``scored_share`` is scored over scheduled sessions."""

    scheduled_days: int | None = None
    scored_days: int | None = None
    void_days: int | None = None
    scored_share: float | None = None
    first_scored_day: str | None = None
    last_scored_day: str | None = None


class RegimesOut(_Out):
    state: Literal["not_recorded"] = "not_recorded"
    regimes_covered: None = None
    detail: str = _NO_REGIMES


class DrawdownOut(_Out):
    """The worst of the contestants' latest recorded drawdown checks. The cap is that check's own.

    ``contestant_id`` is also null when the recorded check names no contestant."""

    state: Literal["recorded", "not_recorded"]
    contestant_id: str | None = None
    contestants_checked: int | None = None
    contestants_without_drawdown: int | None = None  # their latest check gave no drawdown
    drawdown: float | None = None
    drawdown_cap: float | None = None
    headroom: float | None = None
    breached: bool | None = None
    recorded_at: str | None = None
    detail: str = _HEADROOM


class PaperRunOut(_Out):
    state: Literal[
        "ok", "no_paper_runs", "data_not_configured", "config_invalid", "not_installed", "refused"
    ]
    problem: str | None = None  # the ledger's refusal code, or the missing package
    season_id: str | None = None
    last_recorded_at: str | None = None
    unreadable_seasons: int = 0  # any of them could be later than the one shown
    truncated: bool = False
    coverage: CoverageOut
    regimes: RegimesOut
    drawdown: DrawdownOut


class RiskRegimeOut(_Out):
    mode: Mode
    live_execution: LiveExecutionOut
    generated_at: str
    guardrails: GuardrailsOut
    walk_forward_plan: WalkForwardPlanOut
    latest_paper_run: PaperRunOut


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:  # an integer too large for a float
        return None
    return number if math.isfinite(number) else None


# -- the plan ------------------------------------------------------------------------------


def _plan(database_path: Any, plan: PostureOut, owner: bool) -> tuple[str, Mapping[str, Any]]:
    """``(state, extension)``; the extension is empty unless the state is ``planned``."""
    if plan.plan == "unreadable":
        return "unreadable", {}
    if plan.plan != "locked":
        return "no_plan", {}
    if not owner:
        return "owner_only", {}
    try:
        extension = locked_plan_extension(database_path)
    except Conflict:
        return "unreadable", {}
    return ("planned", extension) if extension else ("no_plan", {})


def _plan_limit(state: str, extension: Mapping[str, Any], name: str) -> LimitOut:
    if state == "no_plan":
        return LimitOut(state="not_configured")
    if state != "planned":
        return LimitOut(state=state, source="locked_plan")
    portfolio = extension.get("portfolio")
    value = _number(portfolio.get(name)) if isinstance(portfolio, Mapping) else None
    if value is None:
        return LimitOut(state="unreadable", source="locked_plan")
    return LimitOut(state="configured", value=value, source="locked_plan")


def _walk_forward(state: str, extension: Mapping[str, Any]) -> WalkForwardPlanOut:
    if state != "planned":
        return WalkForwardPlanOut(state=state)
    try:
        walk = extension["walk_forward"]
        return WalkForwardPlanOut(
            state="planned", **{name: walk[name] for name in ("start", "end", "test_years")}
        )
    except (LookupError, TypeError, ValueError):
        return WalkForwardPlanOut(state="unreadable")


# -- the paper record ----------------------------------------------------------------------


def _breached(row: Mapping[str, Any], headroom: float | None) -> bool | None:
    """The monitor fires at the cap, not only above it. None when the record cannot say."""
    fired = row.get("fired")
    listed = isinstance(fired, list)
    if (listed and "max_drawdown" in fired) or (headroom is not None and headroom <= 0):
        return True
    return False if listed or headroom is not None else None


def _drawdown(ledger: Any) -> DrawdownOut:
    """The worst of the contestants' latest ``fast_triggers`` results, if any gives a drawdown."""
    latest = {
        row.get("contestant_id"): row
        for row in ledger.rows("interventions")  # in recorded order, so the last one stays
        if row.get("monitor") == "fast_triggers"
    }
    checks = []
    for contestant, row in latest.items():
        seen, cap = _number(row.get("drawdown")), _number(row.get("max_drawdown"))
        if seen is None:
            continue
        headroom = None if cap is None else cap - seen
        checks.append(
            DrawdownOut(
                state="recorded",
                contestant_id=contestant,
                drawdown=seen,
                drawdown_cap=cap,
                headroom=headroom,
                breached=_breached(row, headroom),
                recorded_at=row["recorded_at"],
            )
        )
    counts = {
        "contestants_checked": len(latest) or None,
        "contestants_without_drawdown": len(latest) - len(checks) if latest else None,
    }
    if not checks:
        return DrawdownOut(state="not_recorded", **counts)
    capped = all(check.headroom is not None for check in checks)
    # A breach comes first, so that a contestant without a cap cannot hide it.
    worst = min(
        checks,
        key=lambda check: (
            check.breached is not True,
            check.headroom if capped else -check.drawdown,
        ),
    )
    return worst.model_copy(update=counts)


def _last_recorded(ledger: Any) -> str | None:
    """When the season's newest row was written, or None for a season that has not started."""
    return ledger._last()["recorded_at"] if ledger.started else None


def _season(ledger: Any) -> dict[str, Any]:
    ledger.verify_chain()
    scored = sorted({row["trading_date"] for row in ledger.rows("daily_scores")})
    scheduled = len(ledger.schedule)
    return {
        "coverage": CoverageOut(
            scheduled_days=scheduled,
            scored_days=len(scored),
            void_days=len(ledger.rows("void_days")),
            scored_share=len(scored) / scheduled if scheduled else None,
            first_scored_day=scored[0] if scored else None,
            last_scored_day=scored[-1] if scored else None,
        ),
        "drawdown": _drawdown(ledger),
    }


def _paper_run(state: str, **found: Any) -> PaperRunOut:
    empty = {"coverage": CoverageOut(), "drawdown": DrawdownOut(state="not_recorded")}
    return PaperRunOut(state=state, regimes=RegimesOut(), **{**empty, **found})


def latest_season(
    store: Any, read: Callable[[Any], dict[str, Any]]
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """``(state, about, read(ledger))`` of the started season with the newest record, by the
    ledgers' own clocks. ``about`` names the season, a problem and the seasons not looked at.
    The last part is empty unless the state is ``ok``. ``read`` verifies the hash chain first. What
    it gave is used again while the ledger is unchanged, by the rules of ``_season_readings.py``;
    each caller has a copy of its own."""
    try:
        root = _seasons_root(store)
    except _Refused as refused:
        missing = refused.state == "not_configured"
        return "data_not_configured" if missing else "config_invalid", {}, {}
    try:
        import tessera_trading_tournament.season_ledger  # noqa: F401 - is it installed

        names, truncated = _season_ids(root)
    except ModuleNotFoundError as error:
        return "not_installed", {"problem": _missing(error)}, {}
    except _Refused as refused:
        return "refused", {"problem": refused.problem}, {}
    started, problems = [], []
    for name in names:
        try:
            at = _read_kept_ledger(root, name, _last_recorded)
        except _Refused as refused:
            problems.append(refused.problem or refused.state)
        else:
            if at is not None:
                started.append((at, name))
    seen = {"unreadable_seasons": len(problems), "truncated": truncated}
    if not started:
        if problems:
            return "refused", {"problem": problems[0], **seen}, {}
        return "no_paper_runs", seen, {}
    at, name = max(started)
    try:
        found = _read_kept_ledger(root, name, read)
    except _Refused as refused:
        problem = refused.problem or refused.state
        return "refused", {"problem": problem, "season_id": name, **seen}, {}
    return "ok", {"season_id": name, "last_recorded_at": at, **seen}, found


def latest_paper_run(store: Any) -> PaperRunOut:
    state, about, found = latest_season(store, _season)
    return _paper_run(state, **about, **found)


def guardrails(plan: PostureOut, state: str, extension: Mapping[str, Any]) -> GuardrailsOut:
    """The limits in force. ``state`` and ``extension`` are the answer of :func:`_plan`."""
    unset = LimitOut(state="not_configured")  # nothing on an instance sets these
    return GuardrailsOut(
        live_execution=LiveExecutionOut(),
        kill_switch=kill_switch(),
        plan=plan.plan,
        drawdown_cap=unset,
        max_position_weight=_plan_limit(state, extension, "single_name_cap"),
        max_gross_exposure=_plan_limit(state, extension, "gross_exposure"),
        max_net_exposure=unset,
        max_daily_turnover=unset,
    )


def risk_regime(
    store: Any, *, owner: bool, mode: Mode = "paper", now: datetime | None = None
) -> RiskRegimeOut:
    """The whole answer. ``owner`` says whether the caller may read the locked plan's values."""
    plan = posture(store.database_path)
    state, extension = _plan(store.database_path, plan, owner)
    return RiskRegimeOut(
        mode=mode,
        live_execution=LiveExecutionOut(),
        generated_at=_utc(now or datetime.now(UTC)),
        guardrails=guardrails(plan, state, extension),
        walk_forward_plan=_walk_forward(state, extension),
        latest_paper_run=latest_paper_run(store),
    )
