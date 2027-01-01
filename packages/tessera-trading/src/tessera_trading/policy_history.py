"""The Trading policy in force, and the stored changes of the module and its plans.

Read-only. The policy is the one the risk limits diagnostic reports. The history is what the
instance stored: the module's proposals (enable, disable, configure) and the versions of
experiments with a Trading part. Each is shown to those who may read the record itself: a proposal
needs ``modules:read``, and a plan is the owner's. A configuration is reduced to the mode it sets.
Nothing stores when the kill switch was switched, so only its state now is reported.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from tessera_control.trading_plugins import module_change_records
from tessera_trading import TradingModuleConfig
from tessera_trading.promotion_readiness import TradingPostureOut, _posture
from tessera_trading.risk_limits import PolicyOut, _policy
from tessera_trading.risk_regime import _plan
from tessera_trading.safety import LiveExecutionOut, Mode
from tessera_trading.summary import KillSwitchOut, _utc, kill_switch, posture

MAX_CHANGES = 20

Kind = Literal["module_enable", "module_disable", "module_configure", "plan_lock"]
Status = Literal["proposed", "approved", "locked", "rejected", "withdrawn", "superseded"]
_SUBJECTS: dict[Kind, str] = {
    "module_enable": "Enabling the module",
    "module_disable": "Disabling the module",
    "module_configure": "A change of the module's configuration or version",
    "plan_lock": "A version of a Trading plan",
}
_OUTCOMES: dict[Status, str] = {
    "proposed": "was proposed and is not decided yet.",
    "approved": "was approved and applied.",
    "locked": "was locked.",
    "rejected": "was rejected.",
    "withdrawn": "was withdrawn before a decision.",
    "superseded": "was closed because another change was approved first.",
}
_CLOSED = ("withdrawn", "superseded")  # stored as rejected, with this approval class
_UNREADABLE = "The module's stored configuration cannot be read, so its mode is not determined."


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ModuleStateOut(_Out):
    """The module's stored state. All values are null unless ``state`` is ``recorded``.

    ``restricted``: the caller may not read module settings (``modules:read``)."""

    state: Literal["recorded", "not_recorded", "restricted", "unreadable"]
    enabled: bool | None = None
    revision: int | None = None
    module_version: str | None = None
    updated_at: str | None = None


class PolicyChangeOut(_Out):
    """One stored record at its latest step. ``at`` and the actor are those of the decision, or of
    the proposal while it is not decided. ``actor`` is the kind of account, which is not evidence
    that a person acted. ``actor_id`` and the plan references are null for all but the owner."""

    id: str
    at: str
    kind: Kind
    status: Status
    detail: str
    proposed_at: str
    actor: Literal["human", "agent", "system", "unknown"]
    actor_id: str | None = None
    configured_mode: Literal["data_only", "plan"] | None = None  # enable and configure only
    experiment_id: str | None = None
    version: int | None = None
    digest: str | None = None


class PolicyHistoryListOut(_Out):
    """``total`` counts the records this caller may read, and is null when none may be or can be.

    ``plan_changes`` says whether plan versions are among them."""

    state: Literal["recorded", "none_recorded", "restricted", "unreadable"]
    plan_changes: Literal["included", "owner_only"]
    total: int | None = None
    truncated: bool = False
    changes: list[PolicyChangeOut] = []  # newest first


class PolicyHistoryOut(_Out):
    mode: Mode
    live_execution: LiveExecutionOut
    generated_at: str
    posture: TradingPostureOut
    policy: PolicyOut
    kill_switch: KillSwitchOut
    module: ModuleStateOut
    history: PolicyHistoryListOut


def _in_force(database_path: Any, owner: bool) -> tuple[TradingPostureOut, PolicyOut]:
    try:
        plan = posture(database_path)
        state, _extension = _plan(database_path, plan, owner)
        return _posture(database_path, plan), _policy(database_path, state)
    except (sqlite3.Error, ValueError):  # ValueError: a stored configuration that is not JSON
        found = TradingPostureOut(state="not_determined", plan="unreadable", detail=_UNREADABLE)
        return found, PolicyOut(state="unreadable", source="module_config")


def _configured(row: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """``(mode, plan reference)`` that an enable or configure sets; neither when not valid."""
    if row["action"] not in ("enable", "configure"):
        return None, None
    try:
        config = TradingModuleConfig.model_validate_json(row["config_json"])
    except ValueError:
        return None, None
    return config.mode or "plan", config.experiment_ref


def _change(row: Mapping[str, Any], owner: bool) -> PolicyChangeOut:
    plan = row["action"] == "lock"
    kind: Kind = "plan_lock" if plan else f"module_{row['action']}"
    status = row["approval_class"] if row["approval_class"] in _CLOSED else row["status"]
    mode, ref = _configured(row)
    experiment_id, digest = row["experiment_id"], row["content_digest"]
    if ref is not None:
        experiment_id, digest = ref.split("@", 1)
    actor = "system" if row["by_system"] else row["actor_role"] or "unknown"
    private = {
        "actor_id": row["actor_id"],
        "experiment_id": experiment_id,
        "version": row["version"],
        "digest": digest,
    }
    return PolicyChangeOut(
        id=row["id"],
        at=row["at"],
        kind=kind,
        status=status,
        detail=f"{_SUBJECTS[kind]} {_OUTCOMES[status]}",
        proposed_at=row["created_at"],
        actor=actor,
        configured_mode=mode,
        **(private if owner else {}),
    )


def _stored(
    database_path: Any, *, owner: bool, modules: bool
) -> tuple[ModuleStateOut, PolicyHistoryListOut]:
    plans = "included" if owner else "owner_only"
    if not modules:
        return (
            ModuleStateOut(state="restricted"),
            PolicyHistoryListOut(state="restricted", plan_changes=plans),
        )
    try:
        found = module_change_records(database_path, limit=MAX_CHANGES, plans=owner)
    except sqlite3.Error:
        return (
            ModuleStateOut(state="unreadable"),
            PolicyHistoryListOut(state="unreadable", plan_changes=plans),
        )
    row, total = found["module"], found["total"]
    module = ModuleStateOut(state="not_recorded")
    if row is not None:
        module = ModuleStateOut(state="recorded", **{**row, "enabled": bool(row["enabled"])})
    changes = [_change(item, owner) for item in found["changes"]]
    history = PolicyHistoryListOut(
        state="recorded" if total else "none_recorded",
        plan_changes=plans,
        total=total,
        truncated=total > len(changes),
        changes=changes,
    )
    return module, history


def policy_history(
    store: Any, *, owner: bool, modules: bool, mode: Mode = "paper", now: datetime | None = None
) -> PolicyHistoryOut:
    """The whole answer. ``owner`` says whether the caller may read plans and their references,
    ``modules`` whether the caller may read the module's settings and proposals."""
    found, policy = _in_force(store.database_path, owner)
    module, history = _stored(store.database_path, owner=owner, modules=modules)
    return PolicyHistoryOut(
        mode=mode,
        live_execution=LiveExecutionOut(),
        generated_at=_utc(now or datetime.now(UTC)),
        posture=found,
        policy=policy,
        kill_switch=kill_switch(),
        module=module,
        history=history,
    )
