"""The ``purged_walk_forward`` required-check verifier (ADR 0192 section 3; platform patch 1).

Registered at import (``campaign_store`` imports this module). A campaign pinning a module
that requires ``purged_walk_forward`` is admitted only when:

* the module declares its split parameters (``split_policy(config, resolve=...)`` over the
  module's enabled config and its locked plan); a module that cannot is refused;
* the spec has at least one stage with ``gate_evidence`` (``split_evidence_missing``);
* every such stage's split lock exists and its stored members reproduce the recorded digests
  (``split_lock_missing``), and is a purged walk-forward fold whose embargo and label horizon
  are at least the declared ones, with disjoint train/test/embargo/purged sets and a sealed
  holdout that is present, untouched and inside the plan's sealed window
  (``split_policy.walk_forward_lock_problem``);
* the locks are reconciled with the plan (``fold_*``, ``calendar_*``): the policy declares the
  walk-forward start and end, the test years and the sealed window; there is exactly one lock
  per declared test year and no other; each fold tests one declared year; every session lies in
  the declared range; and the locks agree on one calendar (no session dropped or invented
  between two folds); each fold tests every session of its year on that calendar
  (``fold_year_incomplete``); and every lock carries the same sealed holdout
  (``holdout_inconsistent``). A calendar pinned by digest in the plan is not yet checked;
* a stage whose ``gate_evidence`` names a lock set (``split_lock_ids``, the stage that measures
  every fold) names exactly the full set of fold locks above (``fold_set_incomplete``), at most
  one stage does (``fold_set_duplicated``), and each of its declared metrics is on the ``test``
  partition (``fold_set_partition``). Two single-lock stages may still share a fold lock;
* when the locked plan names its scored stage (``scoring.gate_stage``), the campaign has that
  gate stage and it measures exactly the full set of fold locks; otherwise the campaign is
  refused with ``score_stage_not_planned`` (409), the code a gate score would get later
  (review M3). A plan that names no stage, or declares no readable scoring terms, is admitted
  as before (a gate score still refuses unreadable terms).
* when the module's current locked plan marks ``scoring.unscored`` (it takes no score), the
  campaign must bind that plan (``role: plan``) and may have no gate stage, no ``role: gate``
  binding and no stage claiming an evaluation holdout; otherwise it is refused with
  ``score_plan_unscored`` (409). Such a campaign still needs a readable split policy; the
  per-lock, reconciliation, lock-set and planned-stage rules quantify over gate-stage fold
  locks, of which it has none, so they are skipped (``unscored_plan_admitted``).
* a campaign that is exactly the holdout opening its module's current locked plan pre-registered
  (``holdout_admission.exemption_applies``) has one final stage and may carry no gate evidence.
  It needs a readable split policy and enforced plan terms, and the fold rules are skipped the
  same way (``planned_holdout_admitted``). One that opens a plan-sealed holdout but breaks a
  condition is refused with that condition's own code.

Everything else fails closed with ``required_check_failed: purged_walk_forward: <reason>``.
"""

from __future__ import annotations

import math
import re
import sqlite3
from typing import Any

from .campaign_models import KEY_PATTERN
from .gate_evidence_splits import verified_lock_members
from .plan_enforcement import plan_enforcement_problem
from .research_checks import (
    PURGED_WALK_FORWARD,
    REQUIRED_CHECK_FAILED,
    RequiredCheckRefused,
    register_check_verifier,
)
from .split_policy import KIND, lock_policy_record, walk_forward_lock_problem


def _fail(reason: str, detail: str) -> RequiredCheckRefused:
    return RequiredCheckRefused(REQUIRED_CHECK_FAILED, PURGED_WALK_FORWARD, f"{reason}: {detail}")


def _holdout_snapshot_pin(value: Any) -> tuple[str, str] | None:
    """The plan's optional sealed-holdout snapshot reference (review R-6): a snapshot id and
    digest, never data. Absent is None; a malformed pin fails closed."""
    if value is None:
        return None
    snapshot_id = value.get("snapshot_id") if isinstance(value, dict) else None
    digest = value.get("digest") if isinstance(value, dict) else None
    if (
        not isinstance(snapshot_id, str)
        or not snapshot_id
        or not isinstance(digest, str)
        or len(digest) != 64
        or any(char not in "0123456789abcdef" for char in digest)
    ):
        raise _fail("split_policy_unavailable", "the sealed holdout snapshot pin is malformed")
    return snapshot_id, digest


_CLAIM_SCOPE = re.compile(r"[a-z0-9][a-z0-9._:/-]{0,127}")


def _holdout_claim_scope(value: Any) -> str | None:
    """The plan's optional sealed-holdout claim scope: the one claim it authorises on the
    pinned snapshot. Absent is None; anything but a string matching the core ``ClaimScope``
    pattern fails closed."""
    if value is None:
        return None
    if not isinstance(value, str) or _CLAIM_SCOPE.fullmatch(value) is None:
        raise _fail("split_policy_unavailable", "the sealed holdout claim scope is malformed")
    return value


_METRIC_NAME = re.compile(r"[a-z][a-z0-9_.]{0,63}")
_INPUT_NAME = re.compile(KEY_PATTERN)


def _names(value: Any, pattern: re.Pattern[str], low: int, high: int) -> list[str] | None:
    """``value`` as a list of ``low``..``high`` distinct names matching ``pattern``, else
    ``None``."""
    if not isinstance(value, list) or not low <= len(value) <= high:
        return None
    if not all(isinstance(item, str) and pattern.fullmatch(item) for item in value):
        return None
    return list(value) if len(set(value)) == len(value) else None


def _holdout_statistic(value: Any) -> dict[str, Any] | None:
    """The plan's optional sealed-holdout statistic (ADR 0343): the one metric that is the
    holdout statistic, 0-8 further metrics the stage may report, and 1-8 model input names.
    Absent is None; anything else malformed fails closed. ``report`` reads as ``[]`` when
    the plan omits it."""
    if value is None:
        return None
    malformed = _fail("split_policy_unavailable", "the sealed holdout statistic is malformed")
    if not isinstance(value, dict) or set(value) - {"metric", "report", "model_inputs"}:
        raise malformed
    metric = value.get("metric")
    report = _names(value.get("report", []), _METRIC_NAME, 0, 8)
    models = _names(value.get("model_inputs"), _INPUT_NAME, 1, 8)
    if (
        not isinstance(metric, str)
        or _METRIC_NAME.fullmatch(metric) is None
        or report is None
        or metric in report
        or models is None
    ):
        raise malformed
    return {"metric": metric, "report": report, "model_inputs": models}


_SLICE_LABEL = re.compile(r"[a-z][a-z0-9_]{0,63}")
_GATE_CARD_REQUIRED = {
    "version",
    "statistic",
    "periods_metric",
    "min_periods",
    "alpha_slice",
    "frozen_from",
    "on_fail",
    "on_fail_text",
    "on_pass_text",
}


def _real(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _error_budget_allocation(value: Any) -> dict[str, Any] | None:
    """The plan's optional ``error_budget_allocation``: ``total_alpha`` and 1-32 labelled
    slices that do not add up to more than it. Absent is None; malformed fails closed."""
    if value is None:
        return None
    malformed = _fail("split_policy_unavailable", "the error budget allocation is malformed")
    if not isinstance(value, dict) or set(value) != {"total_alpha", "slices"}:
        raise malformed
    total, slices = value["total_alpha"], value["slices"]
    if (
        not _real(total)
        or not 0 < total < 1
        or not isinstance(slices, list)
        or not 1 <= len(slices) <= 32
    ):
        raise malformed
    for item in slices:
        if (
            not isinstance(item, dict)
            or set(item) != {"label", "alpha"}
            or not isinstance(item["label"], str)
            or _SLICE_LABEL.fullmatch(item["label"]) is None
            or not _real(item["alpha"])
            or not 0 < item["alpha"] < 1
        ):
            raise malformed
    if (
        len({item["label"] for item in slices}) != len(slices)
        or math.fsum(item["alpha"] for item in slices) > total + 1e-12
    ):
        raise malformed
    return value


def _data_contract(value: Any) -> dict[str, Any] | None:
    """The plan's optional ``data_contract``: how its cuts are made. Absent is None; an unknown
    key or a malformed value fails closed."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise _fail("split_policy_unavailable", "the data contract is malformed")
    lookback = value.get("test_lookback_sessions", 1)
    excluded = value.get("excluded_fields", {})
    if (
        set(value)
        - {
            "cut_mode",
            "cut_format",
            "test_lookback_sessions",
            "excluded_fields",
            "replay_policy",
        }
        or value.get("cut_mode") not in ("vintages", "latest")
        or value.get("cut_format") not in ("inline", "segmented")
        or type(lookback) is not int
        or lookback < 1
        or not isinstance(value.get("replay_policy", ""), str)
        or not isinstance(excluded, dict)
        or not all(
            isinstance(names, list) and names and all(isinstance(name, str) for name in names)
            for names in excluded.values()
        )
    ):
        raise _fail("split_policy_unavailable", "the data contract is malformed")
    return value


def _holdout_gate_card(
    value: Any, statistic: dict[str, Any] | None, allocation: dict[str, Any] | None
) -> dict[str, Any] | None:
    """The plan's optional sealed-holdout gate card, consistent with the statistic and the
    error budget it names. Absent is None; anything malformed or inconsistent fails closed.
    The module validates the full format; core re-checks what a verdict depends on."""
    if value is None:
        return None
    malformed = _fail("split_policy_unavailable", "the sealed holdout gate card is malformed")
    if (
        not isinstance(value, dict)
        or statistic is None
        or allocation is None
        or not _GATE_CARD_REQUIRED <= set(value)
        or set(value) - _GATE_CARD_REQUIRED - {"frozen_code", "post_score_release"}
        or value["version"] != "tessera-holdout-gate-card-v1"
    ):
        raise malformed
    rule, periods, frozen = value["statistic"], value["min_periods"], value["frozen_from"]
    if (
        not isinstance(rule, dict)
        or set(rule) != {"metric", "definition", "comparison", "threshold"}
        or rule["metric"] != statistic["metric"]
        or rule["comparison"] != "gt"
        or not _real(rule["threshold"])
        or value["periods_metric"] not in statistic["report"]
        or type(periods) is not int
        or periods < 2
        or value["alpha_slice"] not in [item["label"] for item in allocation["slices"]]
        or not isinstance(frozen, dict)
        or set(frozen) != set(statistic["model_inputs"])
        or not all(
            isinstance(source, dict)
            and set(source) == {"stage", "output"}
            and all(isinstance(part, str) and part for part in source.values())
            for source in frozen.values()
        )
    ):
        raise malformed
    return value


def _policy_hook_output(connection: sqlite3.Connection, module_id: str | None) -> Any:
    """The raw output of the pinned module's ``split_policy`` hook over its locked plan."""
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
        return hook(config, resolve=resolve)
    except Exception as error:  # noqa: BLE001 - any failure to read the plan fails closed
        raise _fail("split_policy_unavailable", str(error)[:200]) from None


def declared_test_input_tail(
    connection: sqlite3.Connection, module_id: str | None
) -> tuple[int, int] | None:
    """``(tail_days, label_horizon_sessions)`` the pinned module's plan declares, or None when
    it declares no tail (ADR 0342).

    Unlike availability's lenient reader, this fails closed: a module, hook or plan that
    cannot be read, a policy that is not purged walk-forward, a malformed tail or horizon,
    and a tail above ``MAX_TAIL_DAYS`` all raise ``RequiredCheckRefused``."""
    from .fold_input_tail import MAX_TAIL_DAYS, declared_plan_tail

    policy = _policy_hook_output(connection, module_id)
    if not isinstance(policy, dict) or policy.get("kind") != KIND:
        raise _fail("split_policy_unavailable", "the declared policy is not purged walk-forward")
    try:
        tail = declared_plan_tail(policy)
    except ValueError as error:
        raise _fail("split_policy_unavailable", str(error)[:200]) from None
    if tail is not None and tail[0] > MAX_TAIL_DAYS:
        raise _fail(
            "split_policy_unavailable",
            f"the declared tail {tail[0]} exceeds {MAX_TAIL_DAYS} days",
        )
    return tail


def declared_split_policy(connection: sqlite3.Connection, module_id: str | None) -> dict[str, Any]:
    """The pinned module's declared split parameters, read through its locked plan."""
    policy = _policy_hook_output(connection, module_id)
    try:
        embargo = int(policy["embargo_sessions"])
        horizon = int(policy["label_horizon_sessions"])
    except Exception as error:  # noqa: BLE001 - any failure to read the plan fails closed
        raise _fail("split_policy_unavailable", str(error)[:200]) from None
    if policy.get("kind") != KIND or embargo < 0 or horizon < 0:
        raise _fail("split_policy_unavailable", "the declared policy is not purged walk-forward")
    try:
        window = (str(policy["holdout"]["start"]), str(policy["holdout"]["end"]))
        years = sorted({int(year) for year in policy["test_years"]})
        first, last = str(policy["start"]), str(policy["end"])
    except Exception:  # noqa: BLE001 - a policy that cannot name the plan's folds fails closed
        raise _fail(
            "split_policy_unavailable",
            "the declared policy names no start, end, test years and sealed window",
        ) from None
    if not years or not window[0] <= window[1] or not first <= last:
        raise _fail("split_policy_unavailable", "the declared policy ranges are inconsistent")
    statistic = _holdout_statistic(policy["holdout"].get("statistic"))
    allocation = _error_budget_allocation(policy.get("error_budget_allocation"))
    return {
        "holdout_snapshot": _holdout_snapshot_pin(policy["holdout"].get("snapshot")),
        "holdout_claim_scope": _holdout_claim_scope(policy["holdout"].get("claim_scope")),
        # None unless the plan declares ``sealed_holdout.statistic`` (ADR 0343).
        "holdout_statistic": statistic,
        # None unless the plan declares each one.
        "holdout_gate_card": _holdout_gate_card(
            policy["holdout"].get("gate_card"), statistic, allocation
        ),
        "data_contract": _data_contract(policy.get("data_contract")),
        "error_budget_allocation": allocation,
        "embargo_sessions": embargo,
        "label_horizon_sessions": horizon,
        "holdout_window": window,
        "test_years": years,
        "start": first,
        "end": last,
    }


def _sessions(members: dict[str, list[str]]) -> list[str]:
    return sorted(
        {key for name, keys in members.items() if name not in {"holdout", "policy"} for key in keys}
    )


def plan_reconciliation_problem(
    locks: dict[str, dict[str, list[str]]], declared: dict[str, Any]
) -> tuple[str, str] | None:
    """Why the locks do not match the plan's folds, calendar and sealed window, or ``None``."""
    per_year: dict[int, str] = {}
    calendars: dict[str, list[str]] = {}
    for lock_id, members in locks.items():
        record = lock_policy_record(members)
        start, end = record["test_start"][:10], record["test_end"][:10]
        if start[:4] != end[:4] or int(start[:4]) not in declared["test_years"]:
            return (
                "fold_not_in_plan",
                f"split lock {lock_id}: its test window is not a plan test year",
            )
        year = int(start[:4])
        if year in per_year:
            return "fold_year_duplicated", f"split locks {per_year[year]} and {lock_id} test {year}"
        per_year[year] = lock_id
        sessions = _sessions(members)
        used = {key for name in ("train", "test", "purged") for key in members.get(name, ())}
        if any(key[:10] < declared["start"] or key[:10] > declared["end"] for key in used):
            return (
                "calendar_outside_plan",
                f"split lock {lock_id}: a session is outside the plan's range",
            )
        calendars[lock_id] = sessions
    missing = sorted(set(declared["test_years"]) - set(per_year))
    if missing:
        return "fold_year_missing", f"no split lock tests plan year(s) {missing}"
    union = sorted({key for sessions in calendars.values() for key in sessions})
    for lock_id, sessions in calendars.items():
        span = [key for key in union if sessions[0] <= key <= sessions[-1]]
        if span != sessions:
            return (
                "calendar_inconsistent",
                f"split lock {lock_id} is missing sessions another lock has",
            )
    for year, lock_id in per_year.items():
        whole = [key for key in union if int(key[:4]) == year]
        if sorted(locks[lock_id].get("test", ())) != whole:
            return (
                "fold_year_incomplete",
                f"split lock {lock_id} does not test every session of {year}",
            )
    holdouts = {lock_id: sorted(members.get("holdout", ())) for lock_id, members in locks.items()}
    first_id, first_holdout = next(iter(holdouts.items()))
    for lock_id, holdout in holdouts.items():
        if holdout != first_holdout:
            return (
                "holdout_inconsistent",
                f"split locks {first_id} and {lock_id} carry different sealed holdouts",
            )
    return None


def unscored_plan_admitted(connection: sqlite3.Connection, spec: Any, check: str) -> bool:
    """``True`` when the pinned module's current locked plan marks ``scoring.unscored`` and the
    campaign fits it: it binds that plan (``role: plan``), and has no gate stage, no
    ``role: gate`` binding and no stage claiming an evaluation holdout. A campaign under such a
    plan that does not fit is refused with ``score_plan_unscored`` for ``check``. ``False``
    when the plan is not unscored or cannot be read, so the ordinary rules apply."""
    from .experimental_inputs import is_gate_stage
    from .score_terms import (
        SCORE_PLAN_UNSCORED,
        ScoreTermsRefused,
        plan_scoring_object,
        scoring_marks_unscored,
    )

    try:
        experiment_id, digest, terms = plan_scoring_object(
            connection, getattr(spec, "module_id", None)
        )
    except ScoreTermsRefused:
        return False
    if not scoring_marks_unscored(terms):
        return False

    def refuse(detail: str) -> RequiredCheckRefused:
        return RequiredCheckRefused(
            SCORE_PLAN_UNSCORED, check, f"the locked plan is unscored, but {detail}"
        )

    stages = list(getattr(spec, "stages", ()) or ())
    gates = [stage.key for stage in stages if is_gate_stage(spec, stage)]
    if gates:
        raise refuse(f"stage(s) {gates} are gate stages")
    bindings = list(getattr(spec, "experiments", None) or ())
    if any(getattr(binding, "role", None) == "gate" for binding in bindings):
        raise refuse("the campaign binds a gate experiment")
    for stage in stages:
        if getattr(getattr(stage, "evaluation", None), "holdout", None) is not None:
            raise refuse(f"stage {stage.key} claims a holdout")
    if not any(
        getattr(binding, "role", None) == "plan"
        and getattr(binding, "experiment_id", None) == experiment_id
        and getattr(binding, "content_digest", None) == digest
        for binding in bindings
    ):
        raise refuse("the campaign does not bind it: bind the unscored plan (role plan)")
    return True


def planned_holdout_admitted(connection: sqlite3.Connection, spec: Any, check: str) -> bool:
    """``True`` when the campaign is exactly the holdout opening its module's current locked
    plan pre-registered (``holdout_admission.exemption_applies``): it reads the sealed window
    once, under the plan's gate card, so it has no fold and no gate stage to verify. ``False``
    when it opens no plan-sealed holdout, so the ordinary rules apply.

    One that opens a plan-sealed holdout but breaks a condition is refused for ``check`` with the
    condition's own code. At admission ``check_spec_availability`` usually refused it already; a
    verifier called on its own, or for a module that does not require
    ``lookahead_reidentification``, refuses it here all the same."""
    from . import holdout_admission
    from .availability import AvailabilityRefused

    try:
        return holdout_admission.exemption_applies(connection, spec)
    except AvailabilityRefused as error:
        refused = RequiredCheckRefused(
            error.code, check, str(error).removeprefix(f"{error.code}: ")
        )
        if getattr(error, "coded_refusal", False):
            refused.coded_refusal = True  # type: ignore[attr-defined]  # the 409 names the code
        raise refused from None


def verify_purged_walk_forward(connection: sqlite3.Connection, spec: Any) -> None:
    # ``check_spec_availability`` refuses this first at admission; repeated here because
    # ``planned_gate_stage`` reads refused scoring terms as "no planned stage".
    unenforced = plan_enforcement_problem(connection, getattr(spec, "module_id", None))
    if unenforced is not None:
        raise RequiredCheckRefused(unenforced[0], PURGED_WALK_FORWARD, unenforced[1])
    foldless = unscored_plan_admitted(connection, spec, PURGED_WALK_FORWARD)
    if foldless or planned_holdout_admitted(connection, spec, PURGED_WALK_FORWARD):
        # No gate stage means no fold locks: only the split policy itself is checked.
        declared_split_policy(connection, getattr(spec, "module_id", None))
        return
    locks = [
        lock_id
        for stage in getattr(spec, "stages", ()) or ()
        if getattr(stage, "gate_evidence", None) is not None
        for lock_id in stage.gate_evidence.lock_ids
    ]
    if not locks:
        raise _fail("split_evidence_missing", "no stage carries gate_evidence with a split lock")
    declared = declared_split_policy(connection, getattr(spec, "module_id", None))
    verified: dict[str, dict[str, list[str]]] = {}
    for lock_id in dict.fromkeys(locks):
        members = verified_lock_members(connection, lock_id)
        if members is None:
            raise _fail("split_lock_missing", f"split lock {lock_id} is missing or altered")
        problem = walk_forward_lock_problem(
            members,
            required_embargo_sessions=declared["embargo_sessions"],
            required_label_horizon=declared["label_horizon_sessions"],
            holdout_window=declared["holdout_window"],
        )
        if problem is not None:
            raise _fail(problem[0], f"split lock {lock_id}: {problem[1]}")
        verified[lock_id] = members
    problem = plan_reconciliation_problem(verified, declared)
    if problem is not None:
        raise _fail(problem[0], problem[1])
    _check_lock_set_stages(spec, set(verified))
    _check_planned_stage(connection, spec, set(verified))


def planned_gate_stage(connection: sqlite3.Connection, module_id: str | None) -> str | None:
    """The locked plan's ``scoring.gate_stage``, or ``None`` when the plan names no stage or
    declares no readable scoring terms."""
    from .score_terms import ScoreTermsRefused, plan_scoring_terms

    try:
        return plan_scoring_terms(connection, module_id).gate_stage
    except ScoreTermsRefused:
        return None


def _check_planned_stage(connection: sqlite3.Connection, spec: Any, fold_locks: set[str]) -> None:
    """The plan's scored stage is a gate stage of the campaign and measures every fold lock."""
    from .experimental_inputs import is_gate_stage
    from .score_terms import SCORE_STAGE_NOT_PLANNED

    planned = planned_gate_stage(connection, getattr(spec, "module_id", None))
    if planned is None:
        return
    stage = next(
        (
            item
            for item in getattr(spec, "stages", ()) or ()
            if getattr(item, "key", None) == planned
        ),
        None,
    )
    if stage is None or not is_gate_stage(spec, stage):
        raise RequiredCheckRefused(
            SCORE_STAGE_NOT_PLANNED,
            PURGED_WALK_FORWARD,
            f"the locked plan scores stage {planned!r}, which is not a gate stage of the campaign",
        )
    gate = getattr(stage, "gate_evidence", None)
    named = set(getattr(gate, "lock_ids", None) or ()) if gate is not None else set()
    if named != fold_locks:
        raise RequiredCheckRefused(
            SCORE_STAGE_NOT_PLANNED,
            PURGED_WALK_FORWARD,
            f"the locked plan scores stage {planned!r}, which measures split locks "
            f"{sorted(named)}, not every fold lock {sorted(fold_locks)}",
        )


def _check_lock_set_stages(spec: Any, fold_locks: set[str]) -> None:
    """The lock-set rules: the one stage that measures every fold names every fold lock and
    measures the ``test`` partition only (fail closed)."""
    full_stage: str | None = None
    for stage in getattr(spec, "stages", ()) or ():
        gate = getattr(stage, "gate_evidence", None)
        lock_set = getattr(gate, "split_lock_ids", None) if gate is not None else None
        if lock_set is None:
            continue
        key = getattr(stage, "key", "?")
        named = set(lock_set)
        if named != fold_locks:
            missing, extra = sorted(fold_locks - named), sorted(named - fold_locks)
            raise _fail(
                "fold_set_incomplete",
                f"stage {key} names split locks {sorted(named)}; missing {missing}, extra {extra}",
            )
        if full_stage is not None:
            raise _fail(
                "fold_set_duplicated",
                f"stages {full_stage} and {key} both name every fold lock",
            )
        full_stage = key
        metrics = getattr(gate, "metrics", None)
        if not metrics:
            raise _fail("fold_set_partition", f"stage {key} declares no test-partition metric")
        for metric in metrics:
            if getattr(metric, "partition", None) != "test":
                raise _fail(
                    "fold_set_partition",
                    f"stage {key} measures metric {getattr(metric, 'name', '?')} "
                    "off the test partition",
                )


def fold_years(connection: sqlite3.Connection, lock_ids: Any) -> frozenset[int]:
    """The test years the given fold locks cover, read from the stored, digest-verified locks.

    A missing or altered lock raises ``split_lock_missing``; a lock whose policy record names
    no single test year raises ``split_lock_malformed`` (fail closed)."""
    years: set[int] = set()
    for lock_id in lock_ids:
        members = verified_lock_members(connection, lock_id)
        if members is None:
            raise _fail("split_lock_missing", f"split lock {lock_id} is missing or altered")
        record = lock_policy_record(members)
        start, end = record.get("test_start", ""), record.get("test_end", "")
        if len(start) < 4 or start[:4] != end[:4] or not start[:4].isdigit():
            raise _fail("split_lock_malformed", f"split lock {lock_id} names no single test year")
        years.add(int(start[:4]))
    return frozenset(years)


register_check_verifier(PURGED_WALK_FORWARD, verify_purged_walk_forward)
