"""Fail closed on locked-plan terms the plan format accepts but core does not enforce yet.

A plan may lock with these terms before the code that applies them exists. Scoring, admitting
or opening the holdout under such a plan would record that pre-registered rules ran when they
did not, so every path that acts on the plan asks ``plan_enforcement_problem`` and refuses.

Each workstream removes only its own entry here in the change that enforces it:

* WS-A: ``data_contract``;
* WS-C: ``sealed_holdout.gate_card``;
* WS-D: the ``UNENFORCED_SCORING_TERMS`` and ``error_budget_allocation``;
* the change that scores plans by their objectives (``objective_scores``): ``objective_set``.

Reading the terms (``declared_split_policy``) stays allowed; an unset or null term is absent.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from typing import Any

SCORING_TERMS_NOT_ENFORCED = "scoring_terms_not_enforced"
PLAN_TERMS_NOT_ENFORCED = "plan_terms_not_enforced"

UNENFORCED_SCORING_TERMS = (
    "cost",
    "stress",
    "capacity",
    "min_dsr_probability",
    "effective_trials",
    "concentration",
)
# ``declared_split_policy`` key -> the plan field it is read from.
_UNENFORCED_POLICY_TERMS = {
    "holdout_gate_card": "sealed_holdout.gate_card",
    "data_contract": "data_contract",
    "error_budget_allocation": "error_budget_allocation",
    "objective_set": "objective_set",
}


def _plan_extension(connection: sqlite3.Connection, module_id: str) -> Mapping[str, Any]:
    """The module's extension in the locked plan its config names; empty when it names none
    or the plan cannot be read (the caller's own plan reader decides that case)."""
    from .research_experiments import check_experiment_binding
    from .research_module_state import get_state
    from .research_modules import module_namespace
    from .store import Conflict

    config = (get_state(connection, module_id) or {}).get("config") or {}
    ref = config.get("experiment_ref") if isinstance(config, Mapping) else None
    if not isinstance(ref, str) or "@" not in ref:
        return {}
    experiment_id, digest = ref.split("@", 1)
    try:
        version = check_experiment_binding(connection, experiment_id, digest)
        extensions = json.loads(version["content_json"]).get("extensions") or {}
        extension = extensions.get(module_namespace(module_id))
    except (Conflict, ValueError, TypeError, AttributeError):
        return {}
    return extension if isinstance(extension, Mapping) else {}


def _declared_policy(connection: sqlite3.Connection | None, module_id: str) -> Mapping[str, Any]:
    """The module's declared split policy; empty when it declares none or it is unreadable, or
    without a database (a caller that stubs the plan reader), which holds no enabled module."""
    from .research_checks import RequiredCheckRefused
    from .research_split_checks import declared_split_policy

    if connection is None:
        return {}
    try:
        return declared_split_policy(connection, module_id)
    except RequiredCheckRefused:
        return {}


def _extension_value(extension: Mapping[str, Any], field: str) -> Any:
    """The value at a dotted plan field, or ``None`` when any part of the path is unset."""
    value: Any = extension
    for part in field.split("."):
        value = value.get(part) if isinstance(value, Mapping) else None
    return value


def plan_enforcement_problem(
    connection: sqlite3.Connection | None,
    module_id: str | None,
    *,
    declared: Mapping[str, Any] | None = None,
) -> tuple[str, str] | None:
    """``(code, detail)`` when ``module_id``'s current locked plan sets a term core does not
    enforce, else ``None``: ``scoring_terms_not_enforced`` for the scoring terms, then
    ``plan_terms_not_enforced`` for the others.

    The other terms are looked up in the plan itself and in the split policy its module
    declares, so an unreadable policy (a disabled module) does not hide one the plan sets.

    ``declared`` is the plan's split policy when the caller already read it. An unscored plan's
    scoring terms are left to ``scoring.unscored``'s own rules: nothing scores under it. A
    missing or unreadable plan gives ``None``; the callers' ordinary rules refuse that."""
    from .score_terms import SCORING_KEY, scoring_marks_unscored

    if not module_id:
        return None
    extension = _plan_extension(connection, module_id)
    scoring = extension.get(SCORING_KEY)
    if isinstance(scoring, Mapping) and not scoring_marks_unscored(scoring):
        named = [f"scoring.{k}" for k in UNENFORCED_SCORING_TERMS if scoring.get(k) is not None]
        if named:
            return SCORING_TERMS_NOT_ENFORCED, _detail(module_id, named)
    policy = _declared_policy(connection, module_id) if declared is None else declared
    named = [
        field
        for key, field in _UNENFORCED_POLICY_TERMS.items()
        if policy.get(key) is not None or _extension_value(extension, field) is not None
    ]
    return (PLAN_TERMS_NOT_ENFORCED, _detail(module_id, named)) if named else None


def _detail(module_id: str, named: list[str]) -> str:
    return (
        f"the locked plan of {module_id} sets {', '.join(named)}, which this version records "
        "but does not enforce"
    )


__all__ = [
    "PLAN_TERMS_NOT_ENFORCED",
    "SCORING_TERMS_NOT_ENFORCED",
    "UNENFORCED_SCORING_TERMS",
    "plan_enforcement_problem",
]
