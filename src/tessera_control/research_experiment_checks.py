"""Verifiers for the experiment-backed required checks (ADR 0192 section 3, ADR 0194).

Registered at import (``campaign_store`` imports this module), so a pinned module that requires
``kill_rule`` or ``beat_baseline_and_null`` is admitted only when the campaign binds locked
experiments that make those checks machine-checkable (adversarial review 2: H-5, M-2, D-4).

* ``kill_rule``: the spec binds a locked, current plan (``role: plan``) whose content has
  machine-readable ``kill_conditions``. When the pinned module's enabled config names plans
  (``rexp_…@<digest>``, for example Trading's ``experiment_ref``), the bound plan must be one of
  them, so every run of the module is an attempt against the plan the module runs on.
* ``beat_baseline_and_null``: the spec binds a locked, current gate (``role: gate``) whose
  machine-readable ``criteria`` are each measured by a bound gate stage: the criterion's
  ``stage_key`` (or any of the binding's ``stage_keys``) has ``gate_evidence`` declaring the
  metric. That the criteria compare against the baseline and the null is what the owner locked;
  the platform checks that the bar is declared and measured, not its meaning. Under a module
  plan that marks ``scoring.unscored`` the campaign makes no gate claim: it passes when it has
  no gate binding and no gate stage, and is refused with ``score_plan_unscored`` otherwise.
  The planned opening of a plan-sealed holdout makes no gate claim either: its bar is the
  plan's own gate card, so it passes without a gate binding when it meets every condition of
  ``holdout_admission`` and is refused with the broken condition's code otherwise.

``purged_walk_forward`` stays unverifiable here: it needs split-lock partition checks in the
campaign holdout and gate-evidence lanes.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from .research_checks import (
    BEAT_BASELINE_AND_NULL,
    KILL_RULE,
    REQUIRED_CHECK_FAILED,
    RequiredCheckRefused,
    register_check_verifier,
)
from .research_experiments import current_locked, experiment_versions

_REF = re.compile(r"^(rexp_[0-9a-f]{32})@([0-9a-f]{64})$")


def _refs_in(value: Any) -> set[tuple[str, str]]:
    if isinstance(value, str):
        match = _REF.match(value)
        return {(match.group(1), match.group(2))} if match else set()
    if isinstance(value, dict):
        return {ref for item in value.values() for ref in _refs_in(item)}
    if isinstance(value, list):
        return {ref for item in value for ref in _refs_in(item)}
    return set()


def _module_plan_refs(connection: sqlite3.Connection, module_id: str | None):
    from .research_module_state import enabled_rows

    for row in enabled_rows(connection):
        if row["module_id"] == module_id and row["enabled"]:
            return _refs_in(row["config"])
    return set()


def _bound(connection: sqlite3.Connection, spec: Any, role: str):
    """(binding, current locked content) for each binding of ``role`` on its current version."""
    found = []
    for binding in getattr(spec, "experiments", None) or ():
        if binding.role != role:
            continue
        current = current_locked(experiment_versions(connection, binding.experiment_id))
        if current is None or current["content_digest"] != binding.content_digest:
            continue  # superseded or unlocked: not a current bar (admission refuses those anyway)
        found.append((binding, json.loads(current["content_json"])))
    return found


def _fail(check: str, reason: str, detail: str) -> RequiredCheckRefused:
    return RequiredCheckRefused(REQUIRED_CHECK_FAILED, check, f"{reason}: {detail}")


def verify_kill_rule(connection: sqlite3.Connection, spec: Any) -> None:
    plans = _bound(connection, spec, "plan")
    if not plans:
        raise _fail(KILL_RULE, "plan_not_bound", "bind the current locked plan (role plan)")
    module_refs = _module_plan_refs(connection, getattr(spec, "module_id", None))
    if module_refs:
        plans = [
            (binding, content)
            for binding, content in plans
            if (binding.experiment_id, binding.content_digest) in module_refs
        ]
        if not plans:
            raise _fail(
                KILL_RULE,
                "plan_not_module_plan",
                "the bound plan is not the plan the pinned module runs on",
            )
    if not any(content.get("kill_conditions") for _, content in plans):
        raise _fail(
            KILL_RULE,
            "kill_conditions_missing",
            "the bound plan has no machine-readable kill_conditions",
        )


def _declared(spec: Any) -> dict[str, set[str]]:
    declared: dict[str, set[str]] = {}
    for stage in getattr(spec, "stages", ()) or ():
        evidence = getattr(stage, "gate_evidence", None)
        if evidence is not None:
            declared[stage.key] = {metric.name for metric in evidence.metrics}
    return declared


def unmeasured_criteria(binding: Any, content: dict[str, Any], spec: Any) -> list[str]:
    """Criteria of a bound gate that no bound gate stage measures (H-5)."""
    declared = _declared(spec)
    stages = list(binding.stage_keys) if binding.stage_keys else list(declared)
    missing = []
    for criterion in content.get("criteria") or ():
        keys = [criterion["stage_key"]] if criterion.get("stage_key") else stages
        if not any(criterion["metric"] in declared.get(key, ()) for key in keys):
            where = criterion.get("stage_key") or "any bound stage"
            missing.append(f"{criterion['metric']}@{where}")
    return missing


def verify_beat_baseline_and_null(connection: sqlite3.Connection, spec: Any) -> None:
    from .research_split_checks import planned_holdout_admitted, unscored_plan_admitted

    if unscored_plan_admitted(connection, spec, BEAT_BASELINE_AND_NULL):
        return
    if planned_holdout_admitted(connection, spec, BEAT_BASELINE_AND_NULL):
        return
    gates = _bound(connection, spec, "gate")
    if not gates:
        raise _fail(
            BEAT_BASELINE_AND_NULL, "gate_not_bound", "bind the current locked gate (role gate)"
        )
    for binding, content in gates:
        if not content.get("criteria"):
            raise _fail(
                BEAT_BASELINE_AND_NULL,
                "criteria_missing",
                f"gate {binding.experiment_id} has no machine-readable criteria",
            )
        missing = unmeasured_criteria(binding, content, spec)
        if missing:
            raise _fail(
                BEAT_BASELINE_AND_NULL,
                "criteria_unmeasured",
                "no bound gate stage declares " + ", ".join(missing),
            )


register_check_verifier(KILL_RULE, verify_kill_rule)
register_check_verifier(BEAT_BASELINE_AND_NULL, verify_beat_baseline_and_null)
