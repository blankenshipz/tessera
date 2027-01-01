"""The Trading mode, the risk limits in force, and what is refused or needs attention now.

Read-only. The mode is the one promotion readiness reports, and the limits are those of the risk
and regime diagnostics. The policy is the locked plan that the module's approved config names; its
digest is a reference to the plan, so like the plan's values it is shown to the owner only. No
season ledger is read. What is not set is null with a state.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from tessera_control.trading_plugins import module_instance_config, trading_plugin_report
from tessera_trading import TradingModuleConfig
from tessera_trading.promotion_readiness import TradingPostureOut, _posture
from tessera_trading.risk_regime import GuardrailsOut, _plan, guardrails
from tessera_trading.safety import LiveExecutionOut, Mode
from tessera_trading.summary import (
    IssueOut,
    KillSwitchOut,
    PluginOut,
    _issues,
    _utc,
    posture,
    vendor_data,
)

Severity = Literal["block", "warning", "info"]
_SEVERITIES = ("block", "warning", "info")
_NO_PLAN = "Campaign admission, gate scoring and the holdout are refused without a Trading plan."
_BLOCKS = {"kill_switch_engaged", "custody_tier_mismatch"}  # warnings of the summary
_ISSUES = {
    "plugin_failed": "A Trading plugin did not load, so what it adds is missing.",
    "data_not_configured": "Research data is not configured on this instance.",
    "data_invalid": "The research-data configuration cannot be used.",
    "custody_tier_mismatch": "The source's configured data class does not match its licence, so "
    "the source is refused.",
    "connector_unavailable": "The connector is configured, but it is not available.",
    "archive_missing": "The configured local archive does not exist.",
    "archive_unreadable": "The configured local archive cannot be read.",
    "archive_manifest_missing": "The configured local archive has no manifest.",
}


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PolicyOut(_Out):
    """The locked plan the limits come from. ``digest`` is the content digest of its locked
    version. Both references are null unless ``state`` is ``configured``.

    ``not_recorded``: the plan is readable, but the config does not give its reference."""

    state: Literal["configured", "not_configured", "owner_only", "unreadable", "not_recorded"]
    experiment_id: str | None = None
    digest: str | None = None
    source: Literal["module_config"] | None = None


class RiskNoticeOut(_Out):
    """``block``: something is refused because of this, and ``detail`` says what. ``warning``:
    something is wrong or cannot be checked. ``info``: something is not set. ``subject`` is the
    part of the module it is about."""

    severity: Severity
    code: str
    subject: str
    detail: str


class RiskLimitsOut(_Out):
    mode: Mode
    live_execution: LiveExecutionOut
    generated_at: str
    posture: TradingPostureOut
    guardrails: GuardrailsOut
    policy: PolicyOut
    notices: list[RiskNoticeOut]  # blocks first, then warnings


def _policy(database_path: Any, state: str) -> PolicyOut:
    """``state`` is the plan state for this caller; only an owner's ``planned`` is looked up."""
    if state == "no_plan":
        return PolicyOut(state="not_configured")
    if state != "planned":
        return PolicyOut(state=state, source="module_config")
    try:
        config = module_instance_config(database_path)
        ref = TradingModuleConfig.model_validate(dict(config or {})).experiment_ref
    except (sqlite3.Error, ValidationError):
        ref = None
    if ref is None:
        return PolicyOut(state="not_recorded")
    experiment_id, digest = ref.split("@", 1)
    return PolicyOut(
        state="configured", experiment_id=experiment_id, digest=digest, source="module_config"
    )


def _mode_notices(found: TradingPostureOut) -> list[RiskNoticeOut]:
    if found.state == "paper":
        return []
    severity, code, detail = "block", "", f"{found.detail} {_NO_PLAN}"
    if found.state == "data_only":
        code = "data_only"
    elif found.plan == "unreadable":
        code = "plan_unreadable"
    elif found.plan == "no_trading_extension":
        code = "plan_without_trading"
    elif found.plan == "none":
        code, detail = "no_locked_plan", f"No Trading plan is locked. {_NO_PLAN}"
    else:
        severity, code, detail = "warning", "mode_not_determined", found.detail
    return [RiskNoticeOut(severity=severity, code=code, subject="posture", detail=detail)]


def _issue_notice(issue: IssueOut, switch: KillSwitchOut) -> RiskNoticeOut:
    """An issue of the summary with its own code and severity, but what is refused is a block."""
    detail = _ISSUES.get(issue.code, "The module summary reports this issue.")
    if issue.subject == "kill_switch":
        detail = switch.detail
    severity = "block" if issue.code in _BLOCKS else issue.severity
    return RiskNoticeOut(severity=severity, code=issue.code, subject=issue.subject, detail=detail)


def _notices(
    found: TradingPostureOut, issues: Sequence[IssueOut], switch: KillSwitchOut
) -> list[RiskNoticeOut]:
    notices = _mode_notices(found)  # says more than the summary's own posture issue
    notices += [_issue_notice(issue, switch) for issue in issues if issue.subject != "posture"]
    return sorted(notices, key=lambda notice: _SEVERITIES.index(notice.severity))


def risk_limits(
    store: Any, *, owner: bool, mode: Mode = "paper", now: datetime | None = None
) -> RiskLimitsOut:
    """The whole answer. ``owner`` says whether the caller may read the locked plan's values."""
    now = now or datetime.now(UTC)
    plan = posture(store.database_path)
    state, extension = _plan(store.database_path, plan, owner)
    found = _posture(store.database_path, plan)
    rails = guardrails(plan, state, extension)
    plugins = [PluginOut(**row) for row in trading_plugin_report()]
    issues = _issues(plugins, vendor_data(store, now), plan, rails.kill_switch)
    return RiskLimitsOut(
        mode=mode,
        live_execution=LiveExecutionOut(),
        generated_at=_utc(now),
        posture=found,
        guardrails=rails,
        policy=_policy(store.database_path, state),
        notices=_notices(found, issues, rails.kill_switch),
    )
