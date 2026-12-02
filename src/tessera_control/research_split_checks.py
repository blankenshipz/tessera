"""The ``purged_walk_forward`` required-check verifier (ADR 0192 section 3; platform patch 1).

Registered at import (``campaign_store`` imports this module). A campaign pinning a module
that requires ``purged_walk_forward`` is admitted only when:

* the module declares its split parameters (``split_policy(config, resolve=...)`` over the
  module's enabled config and its locked plan); a module that cannot is refused;
* the spec has at least one stage with ``gate_evidence`` (``split_evidence_missing``);
* every such stage's split lock exists and its stored members reproduce the recorded digests
  (``split_lock_missing``), and is a purged walk-forward fold whose embargo and label horizon
  are at least the declared ones, with disjoint train/test/embargo/purged sets and an untouched
  sealed holdout (``split_policy.walk_forward_lock_problem``).

Everything else fails closed with ``required_check_failed: purged_walk_forward: <reason>``.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from .gate_evidence_splits import verified_lock_members
from .research_checks import (
    PURGED_WALK_FORWARD,
    REQUIRED_CHECK_FAILED,
    RequiredCheckRefused,
    register_check_verifier,
)
from .split_policy import KIND, walk_forward_lock_problem


def _fail(reason: str, detail: str) -> RequiredCheckRefused:
    return RequiredCheckRefused(REQUIRED_CHECK_FAILED, PURGED_WALK_FORWARD, f"{reason}: {detail}")


def declared_split_policy(connection: sqlite3.Connection, module_id: str | None) -> dict[str, Any]:
    """The pinned module's declared split parameters, read through its locked plan."""
    from .research_experiments import locked_experiment_extension
    from .research_module_state import enabled_rows
    from .research_modules import get_module

    try:
        target = get_module(module_id).target
    except Exception:  # noqa: BLE001 - an unregistered module cannot declare a policy
        raise _fail("split_policy_unavailable", f"module {module_id} is not active") from None
    hook = getattr(target, "split_policy", None)
    config = next(
        (
            row["config"]
            for row in enabled_rows(connection)
            if row["module_id"] == module_id and row["enabled"]
        ),
        None,
    )
    if not callable(hook) or config is None:
        raise _fail("split_policy_unavailable", f"module {module_id} declares no split policy")

    def resolve(experiment_id: str, content_digest: str, namespace: str) -> dict[str, Any]:
        return locked_experiment_extension(connection, experiment_id, content_digest, namespace)

    try:
        policy = hook(config, resolve=resolve)
        embargo = int(policy["embargo_sessions"])
        horizon = int(policy["label_horizon_sessions"])
    except Exception as error:  # noqa: BLE001 - any failure to read the plan fails closed
        raise _fail("split_policy_unavailable", str(error)[:200]) from None
    if policy.get("kind") != KIND or embargo < 0 or horizon < 0:
        raise _fail("split_policy_unavailable", "the declared policy is not purged walk-forward")
    return {"embargo_sessions": embargo, "label_horizon_sessions": horizon}


def verify_purged_walk_forward(connection: sqlite3.Connection, spec: Any) -> None:
    locks = [
        stage.gate_evidence.split_lock_id
        for stage in getattr(spec, "stages", ()) or ()
        if getattr(stage, "gate_evidence", None) is not None
    ]
    if not locks:
        raise _fail("split_evidence_missing", "no stage carries gate_evidence with a split lock")
    declared = declared_split_policy(connection, getattr(spec, "module_id", None))
    for lock_id in dict.fromkeys(locks):
        members = verified_lock_members(connection, lock_id)
        if members is None:
            raise _fail("split_lock_missing", f"split lock {lock_id} is missing or altered")
        problem = walk_forward_lock_problem(
            members,
            required_embargo_sessions=declared["embargo_sessions"],
            required_label_horizon=declared["label_horizon_sessions"],
        )
        if problem is not None:
            raise _fail(problem[0], f"split lock {lock_id}: {problem[1]}")


register_check_verifier(PURGED_WALK_FORWARD, verify_purged_walk_forward)
