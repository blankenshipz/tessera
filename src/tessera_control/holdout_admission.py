"""Admission of the one planned holdout opening.

``availability.check_spec_availability`` asks before the ordinary rules run. For a strict spec
that is exactly the holdout campaign its module's current locked plan pre-registered,
``exemption_applies`` lifts two refusals, ``as_of_after_sealed_window_start`` and
``input_after_plan_test_start``: the sealed cut is dated after both. The required checks
``purged_walk_forward`` and ``beat_baseline_and_null`` ask too
(``research_split_checks.planned_holdout_admitted``): this campaign has no fold and no gate stage
for them to verify. Every other check still runs.

A spec that opens no plan-sealed holdout is not this module's concern (False: the ordinary rules
decide). One that does, but breaks a condition, is refused here with the condition's code:

1. one stage, final, with no gate evidence, and no ``role: gate`` binding;
2. a ``role: plan`` binding to the module's current locked plan;
3. the plan's own claim (``campaign_holdout.plan_claim_problem``), under a gate card;
4. the holdout input is an ``as_of_cut`` whose event floor and bound lie in the sealed window;
5. every model input is an output of the stage the card names, from a campaign bound to the
   same plan version, dated at or before the sealed window (``frozen_model_problem``);
6. every other input is pinned by the plan and available at or before the sealed window;
7. ``as_of`` is at or after the holdout input's availability, and not in the future.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any


def _refused(code: str, detail: str) -> Exception:
    from .availability import AvailabilityRefused
    from .campaign_holdout import HTTP_REFUSAL_CODES

    error = AvailabilityRefused(code, detail)
    if code in HTTP_REFUSAL_CODES:
        error.coded_refusal = True  # type: ignore[attr-defined]  # the 409 body names the code
    return error


def exemption_applies(connection: sqlite3.Connection, spec: Any) -> bool:
    """Whether ``spec`` is the planned holdout opening. False for a spec opening no plan-sealed
    holdout; ``AvailabilityRefused`` for one that breaks a condition."""
    from . import campaign_holdout as holdout
    from .availability import AS_OF_REQUIRED, AVAILABLE_AT_REQUIRED, INPUT_NOT_YET_AVAILABLE
    from .campaign_models import normalize
    from .research_split_checks import declared_split_policy

    stages = tuple(getattr(spec, "stages", None) or ())
    module_id = getattr(spec, "module_id", None)
    if module_id is None or not any(
        holdout.reads_plan_sealed_holdout(connection, stage) for stage in stages
    ):
        return False
    if holdout._seals_or_none(connection) is None:
        raise _refused(holdout.PLAN_SEAL_UNREADABLE, "the plan seals cannot be read")

    # 1. One final stage and nothing that scores a gate.
    bindings = tuple(getattr(spec, "experiments", None) or ())
    if len(stages) != 1 or any(binding.role == "gate" for binding in bindings):
        raise _refused(
            holdout.HOLDOUT_CAMPAIGN_NOT_SINGLE_STAGE,
            "a campaign opening a plan-sealed holdout has exactly one stage and binds no gate "
            "experiment",
        )
    normal = normalize(spec)
    stage = normal.stages[0]

    # 3 and 5. The claim this plan authorises, with models frozen as its card says.
    problem = holdout.plan_claim_problem(connection, normal, stage)
    if problem is not None:
        raise _refused(*problem)
    declared = declared_split_policy(connection, module_id)
    if declared.get("holdout_statistic") is None or declared.get("holdout_gate_card") is None:
        raise _refused(
            holdout.HOLDOUT_GATE_CARD_MISSING,
            f"module {module_id}'s locked plan declares no sealed_holdout.gate_card, so the "
            "opening would have no pre-registered verdict",
        )

    # 2. Bound to that plan, so the run is an attempt under it.
    ref = holdout._plan_ref(connection, module_id)
    if not any(
        binding.role == "plan" and (binding.experiment_id, binding.content_digest) == ref
        for binding in bindings
    ):
        raise _refused(
            holdout.HOLDOUT_CLAIM_NOT_PLANNED,
            f"the campaign does not bind module {module_id}'s current locked plan (role plan)",
        )

    # 4. The cut holds the sealed window's rows only.
    item = holdout._holdout_item(stage)
    problem = _window_problem(connection, item.snapshot_id, declared)
    if problem is not None:
        raise _refused(
            holdout.HOLDOUT_INPUT_WINDOW_MISMATCH, f"holdout input {item.name!r}: {problem}"
        )

    # 6. Everything else was known when the window began.
    _check_other_inputs(connection, stage, declared)

    # 7. The opening is dated once the cut existed, and not ahead of now.
    from .availability import snapshot_available_at

    if getattr(spec, "as_of", None) is None:
        # ``check_spec_availability`` refuses this first; a required check may ask without it.
        raise _refused(AS_OF_REQUIRED, "a campaign opening a plan-sealed holdout carries as_of")
    as_of = _instant(spec.as_of)
    available_at = snapshot_available_at(connection, item.snapshot_id)
    if available_at is None:
        raise _refused(
            AVAILABLE_AT_REQUIRED, f"holdout input {item.name!r} declares no available_at"
        )
    if as_of < _instant(available_at):
        raise _refused(
            INPUT_NOT_YET_AVAILABLE,
            f"holdout input {item.name!r} is available at {available_at}, after as_of {spec.as_of}",
        )
    if as_of > _now():
        raise _after_sealed_start(f"as_of {spec.as_of} is in the future")
    return True


def _now() -> datetime:
    return datetime.now(UTC)


def _instant(text: str) -> datetime:
    from .availability import parse_available_at

    parsed = parse_available_at(text)
    assert parsed is not None
    return parsed


def _sealed_start(declared: Mapping[str, Any]) -> datetime:
    return _instant(f"{declared['holdout_window'][0]}T00:00:00Z")


def _after_sealed_start(detail: str) -> Exception:
    from .availability import AS_OF_AFTER_SEALED_WINDOW_START

    return _refused(AS_OF_AFTER_SEALED_WINDOW_START, detail)


def _window_problem(
    connection: sqlite3.Connection, snapshot_id: str, declared: Mapping[str, Any]
) -> str | None:
    """Why the snapshot is not an ``as_of_cut`` of the sealed window alone, or None. An inline
    (v1) cut states its range in its manifest, which availability re-checks against the rows. A
    segmented (v2) one needs the platform's verification record of exactly this manifest."""
    from .campaign_holdout import SEGMENTED_CUT_VERSION, cut_inside_window
    from .cut_manifest_reader import CutManifestUnreadable, read_cut_manifest
    from .dated_rows import CUT_VERSION

    start, end = declared["holdout_window"]
    try:
        raw = read_cut_manifest(connection, snapshot_id)
        if raw is None:
            return "it is not a dated-rows cut"
        manifest = json.loads(raw)
        if not isinstance(manifest, dict) or manifest.get("kind") != "as_of_cut":
            return "it is not an as_of_cut"
        inside = cut_inside_window(raw, start, end)
    except (CutManifestUnreadable, ValueError, TypeError) as error:
        return f"its manifest cannot be read: {error}"
    if manifest.get("version") == SEGMENTED_CUT_VERSION:
        row = connection.execute(
            "SELECT manifest_sha256, segments_root FROM research_cut_verifications "
            "WHERE snapshot_id=?",
            (snapshot_id,),
        ).fetchone()
        if row is None or tuple(row) != (
            hashlib.sha256(raw).hexdigest(),
            manifest.get("segments_root"),
        ):
            return "no verification record covers its segmented manifest"
    elif manifest.get("version") != CUT_VERSION:
        return "its manifest has an unknown version"
    if not inside:
        return f"its event floor and bound are not both inside the sealed window {start} to {end}"
    contract = declared.get("data_contract")
    if contract is not None and manifest.get("mode") != contract["cut_mode"]:
        return f"its mode is not the plan's cut_mode {contract['cut_mode']!r}"
    return None


def _check_other_inputs(
    connection: sqlite3.Connection, stage: Any, declared: Mapping[str, Any]
) -> None:
    """Inputs that are neither the holdout nor a model. ``plan_claim_problem`` has already
    required the plan to pin their digests."""
    from .availability import AVAILABLE_AT_REQUIRED, INPUT_KIND_REFUSED, snapshot_available_at

    skip = {stage.holdout.input, *declared["holdout_statistic"]["model_inputs"]}
    for item in stage.inputs:
        if item.name in skip:
            continue
        if item.kind == "snapshot":
            available_at = snapshot_available_at(connection, item.snapshot_id)
        elif item.kind in ("artifact", "artifact_folder"):
            source = _source_spec(connection, item.campaign_id)
            available_at = None if source is None else source.as_of
        else:
            raise _refused(
                INPUT_KIND_REFUSED, f"input {item.name!r} ({item.kind}) declares no point in time"
            )
        if available_at is None:
            raise _refused(AVAILABLE_AT_REQUIRED, f"input {item.name!r} declares no available_at")
        if _instant(available_at) > _sealed_start(declared):
            raise _after_sealed_start(
                f"input {item.name!r} is available at {available_at}, after the sealed window's "
                f"first day {declared['holdout_window'][0]}"
            )


# -- frozen models (condition 5) -------------------------------------------------------------


def _source_spec(connection: sqlite3.Connection, campaign_id: str) -> Any | None:
    """The stored spec of a source campaign; None when missing or no longer readable."""
    from .campaign_models import parse_spec_json

    row = connection.execute(
        "SELECT spec_json FROM campaigns WHERE id=?", (campaign_id,)
    ).fetchone()
    try:
        spec = None if row is None else parse_spec_json(row[0])
    except ValueError:
        return None
    return spec if hasattr(spec, "as_of") else None


def _trained_under(spec: Any, ref: tuple[str, str], declared: Mapping[str, Any]) -> bool:
    """Whether a source campaign binds exactly this plan version and is dated at or before the
    sealed window."""
    if spec is None or spec.as_of is None or _instant(spec.as_of) > _sealed_start(declared):
        return False
    return any(
        binding.role == "plan" and (binding.experiment_id, binding.content_digest) == ref
        for binding in spec.experiments or ()
    )


# An output row is indexed only for a succeeded attempt; the join says so rather than assume it.
_OUTPUTS = """SELECT io.campaign_id, io.sha256, a.attempt FROM campaign_stage_io io
    JOIN campaign_stage_attempts a ON a.id=io.attempt_id AND a.status='succeeded'
    WHERE io.direction='output' AND io.stage_key=? AND io.path=?"""


def frozen_model_problem(
    connection: sqlite3.Connection,
    stage: Any,
    declared: Mapping[str, Any],
    ref: tuple[str, str] | None,
) -> tuple[str, str] | None:
    """Why a model input is not the pre-registered output of a campaign run under the plan
    ``ref``, or None. The spec pins its sha256; the card names its stage and output path."""
    from .campaign_holdout import HOLDOUT_MODEL_NOT_FROZEN

    by_name = {item.name: item for item in stage.inputs}
    for name, source in sorted(declared["holdout_gate_card"]["frozen_from"].items()):
        item = by_name.get(name)
        why = None
        if item is None or item.kind != "artifact":
            why = "it is not a pinned artifact of an earlier campaign"
        elif item.stage != source["stage"]:
            why = f"it comes from stage {item.stage!r}, not {source['stage']!r}"
        elif (
            connection.execute(
                _OUTPUTS + " AND io.campaign_id=? AND io.name=? AND io.sha256=? LIMIT 1",
                (source["stage"], source["output"], item.campaign_id, item.output, item.sha256),
            ).fetchone()
            is None
        ):
            why = f"no succeeded attempt of its campaign wrote it as {source['output']!r}"
        elif ref is None or not _trained_under(
            _source_spec(connection, item.campaign_id), ref, declared
        ):
            why = (
                "its campaign does not bind this plan version (role plan) with an as_of at or "
                "before the sealed window"
            )
        if why is not None:
            return (
                HOLDOUT_MODEL_NOT_FROZEN,
                f"Stage {stage.key}: model input {name!r} is not the model the plan's gate card "
                f"froze: {why}",
            )
    return None


def frozen_candidates(
    connection: sqlite3.Connection,
    org_id: str,
    project_id: str,
    declared: Mapping[str, Any],
    ref: tuple[str, str],
) -> dict[str, list[dict[str, Any]]]:
    """Every output in the project that ``frozen_model_problem`` would accept, per model name."""
    specs: dict[str, bool] = {}
    found: dict[str, list[dict[str, Any]]] = {}
    for name, source in sorted(declared["holdout_gate_card"]["frozen_from"].items()):
        found[name] = []
        for campaign_id, sha256, attempt in connection.execute(
            _OUTPUTS + " AND io.org_id=? AND io.project_id=? ORDER BY io.campaign_id, a.attempt",
            (source["stage"], source["output"], org_id, project_id),
        ).fetchall():
            if campaign_id not in specs:
                specs[campaign_id] = _trained_under(
                    _source_spec(connection, campaign_id), ref, declared
                )
            if specs[campaign_id]:
                found[name].append(
                    {"campaign_id": campaign_id, "attempt": attempt, "digest": sha256}
                )
    return found


__all__ = ["exemption_applies", "frozen_candidates", "frozen_model_problem"]
