from __future__ import annotations

import ast
import copy
import hashlib
import importlib.util
import json
import pickle
import sys
from pathlib import Path

import pytest
import tessera_robotics as robotics
from pydantic import TypeAdapter, ValidationError
from tessera_robotics import (
    GroupDisjointSplitPolicy,
    GroupKeys,
    InstanceConfigRefused,
    RoboticsExperiment,
    RoboticsModuleConfig,
    check_group_disjointness,
)
from tessera_robotics.models import (
    ACCOUNTING_METRICS,
    OFFLINE_REPLAY_METRICS,
    FrozenDict,
    Identifier,
    Sha256,
    Text,
    Utf8,
)

from tessera_control import research_modules
from tessera_control.research_checks import KNOWN_CHECKS

SRC = Path(__file__).resolve().parents[1] / "src"
REF = "rexp_" + "1" * 32 + "@" + "2" * 64
PLAN = {"mode": "plan", "experiment_ref": REF}
AXES = ("task", "scene", "object", "cell", "capture_session")


def plan(status="LOCKED", **holdout):
    data = robotics.example_experiment()
    data["status"] = status
    data["sealed_holdout"] |= {
        "protocol_sha256": "b" * 64,
        "scoring_rubric_sha256": "c" * 64,
        **holdout,
    }
    return data


def resolver(data):
    def resolve(experiment_id, digest, namespace):
        assert f"{experiment_id}@{digest}" == REF
        assert namespace == "robotics"
        return data

    return resolve


def refusal(data, config=None):
    with pytest.raises(InstanceConfigRefused) as caught:
        robotics.validate_instance_config(config or PLAN, resolve=resolver(data))
    return caught.value.code


def changed(path, value):
    data = robotics.example_experiment()
    target = data
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return data


# -- manifest ----------------------------------------------------------------------------


def test_manifest():
    manifest = robotics.manifest()
    assert manifest.module_id == robotics.MODULE_ID == "tessera.robotics"
    assert (manifest.module_version, manifest.contract_version) == ("0.1.0", "1")
    assert (manifest.display_name, manifest.domain) == ("Robotics", "robotics")
    assert manifest.interfaces == ["MetricVocabulary"]
    # Core knows none of the package's own checks, so the manifest must not claim them.
    assert manifest.required_checks == []
    assert set(robotics.PACKAGE_CHECKS).isdisjoint(KNOWN_CHECKS)
    assert set(robotics.PACKAGE_CHECKS) == {
        "group_disjoint_split",
        "timestamp_sync",
        "safety_envelope_declared",
        "intervention_accounting",
        "sealed_protocol_holdout",
    }
    assert "declaration only" in robotics.PACKAGE_CHECKS["safety_envelope_declared"]


def test_vocabulary_is_namespaced():
    entries = robotics.manifest().metric_vocabulary
    assert {e.name: (e.display_name, e.unit) for e in entries} == (
        robotics.ROBOTICS_METRIC_CATEGORIES
    )
    assert len(entries) == 10
    assert all(entry.name.startswith("robotics.") for entry in entries)


def test_manifest_uses_the_core_contract():
    assert type(robotics.manifest()) is research_modules.ResearchModuleManifest
    assert robotics.InstanceConfigRefused is research_modules.InstanceConfigRefused
    assert importlib.util.find_spec("tessera_robotics._compat") is None


# -- experiment format -------------------------------------------------------------------


def test_example_is_marked_and_schema_is_current():
    example = robotics.example_experiment()
    assert example["status"] == "EXAMPLE"
    assert robotics.validate_experiment(example) == example
    shipped = json.loads(
        (SRC / "tessera_robotics" / robotics.EXPERIMENT_SCHEMA_FILE).read_text(encoding="utf-8")
    )
    assert shipped == RoboticsExperiment.model_json_schema()


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("status",), "FINAL"),
        (("unknown",), 1),
        (("title",), "  "),
        (("task_definitions",), []),
        (("task_definitions", 1, "task_id"), "place-block-in-tray"),
        (("task_definitions", 0, "binary_success_criteria"), []),
        (("task_definitions", 0, "max_episode_seconds"), 0),
        (("task_definitions", 0, "progress_milestones", 0, "fractional_progress"), 0.0),
        (("task_definitions", 0, "progress_milestones", 0, "fractional_progress"), 0.5),
        (("task_definitions", 0, "progress_milestones", 0, "fractional_progress"), 0.6),
        (("task_definitions", 0, "progress_milestones", 3, "fractional_progress"), 1.01),
        (("required_metrics",), ["robotics.unknown"]),
        (("required_metrics",), ["robotics.task_success"]),
        (("sealed_holdout", "tasks"), ["undefined-task"]),
        (("evaluation_ladder", 0, "task_ids"), ["undefined-task"]),
        (("evaluation_ladder", 0, "uses_sealed_holdout"), True),
        (("evaluation_ladder", 1, "stage_id"), "offline-replay"),
    ],
)
def test_invalid_plans_are_refused(path, value):
    with pytest.raises(ValidationError):
        robotics.validate_experiment(changed(path, value))


def test_sealed_stage_is_limited_to_holdout_tasks():
    data = changed(("sealed_holdout", "tasks"), ["stack-two-cups"])
    with pytest.raises(ValidationError, match=r"sealed_holdout\.tasks"):
        robotics.validate_experiment(data)


def test_a_plan_cannot_switch_off_the_no_intervention_rule():
    path = ("task_definitions", 0, "requires_zero_human_intervention")
    with pytest.raises(ValidationError, match="requires_zero_human_intervention"):
        robotics.validate_experiment(changed(path, False))
    data = robotics.example_experiment()
    del data["task_definitions"][0]["requires_zero_human_intervention"]
    task = robotics.validate_experiment(data)["task_definitions"][0]
    assert task["requires_zero_human_intervention"] is True
    schema = RoboticsExperiment.model_json_schema()["$defs"]["TaskSuccessDefinition"]
    assert schema["properties"]["requires_zero_human_intervention"]["const"] is True


@pytest.mark.parametrize("annotation", [Text, Identifier, Sha256, Utf8])
def test_every_text_type_refuses_lone_surrogates(annotation):
    adapter = TypeAdapter(annotation)
    for value in ("\ud800", "a\udfffb"):
        with pytest.raises(ValidationError):
            adapter.validate_python(value)
    assert TypeAdapter(Utf8).validate_python("\U0001f600 é") == "\U0001f600 é"


def test_plan_is_frozen():
    experiment = RoboticsExperiment.model_validate(robotics.example_experiment())
    with pytest.raises(ValidationError):
        experiment.safety_envelope.local_interlock_required = False


# -- safety envelope ---------------------------------------------------------------------


@pytest.mark.parametrize("flag", ["local_interlock_required", "motion_commands_forbidden"])
@pytest.mark.parametrize("value", [False, None, 0, 1, "true"])
def test_safety_invariants_cannot_be_changed(flag, value):
    with pytest.raises(ValidationError):
        robotics.validate_experiment(changed(("safety_envelope", flag), value))


@pytest.mark.parametrize("flag", ["local_interlock_required", "motion_commands_forbidden"])
def test_safety_invariants_default_to_true(flag):
    data = robotics.example_experiment()
    del data["safety_envelope"][flag]
    assert robotics.validate_experiment(data)["safety_envelope"][flag] is True


@pytest.mark.parametrize(
    "limit",
    [
        "max_end_effector_speed_mps",
        "max_joint_velocity_rad_s",
        "max_force_n",
        "max_torque_nm",
        "max_session_duration_s",
    ],
)
@pytest.mark.parametrize("value", [0, -1.0, float("inf"), float("nan"), "1", True])
def test_safety_limits_are_positive_and_finite(limit, value):
    with pytest.raises(ValidationError):
        robotics.validate_experiment(changed(("safety_envelope", limit), value))


@pytest.mark.parametrize("bounds", [[0.5, 0.5], [1.0, 0.0], [0.0, float("inf")], [0.0]])
def test_workspace_bounds_are_ordered_and_finite(bounds):
    with pytest.raises(ValidationError):
        robotics.validate_experiment(
            changed(("safety_envelope", "workspace_bounds_m", "x"), bounds)
        )


# -- instance config ---------------------------------------------------------------------


def test_config_model():
    assert robotics.config_model() is RoboticsModuleConfig
    assert robotics.experiment_extension_model() is RoboticsExperiment
    for bad in (
        {},
        {"mode": "plan"},
        {"mode": "data_only", "experiment_ref": REF},
        {"mode": "other"},
        {"experiment_ref": "rexp_1@2"},
        {**PLAN, "extra": 1},
    ):
        with pytest.raises(ValidationError):
            robotics.validate_instance_config(bad, resolve=resolver(plan()))


def test_locked_sealed_plan_is_accepted():
    robotics.validate_instance_config(PLAN, resolve=resolver(plan()))


def test_unlocked_plans_are_refused():
    assert refusal(robotics.example_experiment()) == "plan_status_example"
    assert refusal(plan("EXAMPLE")) == "plan_status_example"
    assert refusal(plan("DRAFT")) == "plan_status_not_locked"


def test_unsealed_holdout_needs_a_waiver():
    unsealed = {"protocol_artifact_id": None, "protocol_sha256": None}
    assert refusal(plan(**unsealed)) == "plan_holdout_not_sealed"
    waived = plan(**unsealed, seal_waiver="Pilot study: no holdout exists yet.")
    # A waived plan has no sealed holdout, so no stage may claim to use it.
    with pytest.raises(ValidationError, match="seal_waiver"):
        robotics.validate_instance_config(PLAN, resolve=resolver(waived))
    waived["evaluation_ladder"][-1]["uses_sealed_holdout"] = False
    robotics.validate_instance_config(PLAN, resolve=resolver(waived))
    assert robotics.plan_sealed_inputs(waived) == []


@pytest.mark.parametrize("field", ["protocol_sha256", "scoring_rubric_sha256"])
def test_placeholder_digests_do_not_seal(field):
    assert refusal(plan(**{field: "0" * 64})) == "plan_holdout_placeholder_digest"


def test_resolver_is_required_for_a_plan():
    with pytest.raises(ValueError, match="resolver"):
        robotics.validate_instance_config(PLAN)


def test_data_only_reads_no_plan():
    def never(*_):
        raise AssertionError("data_only must not resolve a plan")

    robotics.validate_instance_config({"mode": "data_only"}, resolve=never)
    with pytest.raises(InstanceConfigRefused) as caught:
        robotics.group_split_policy({"mode": "data_only"}, resolve=never)
    assert caught.value.code == "plan_not_configured_data_only"


# -- package checks a plan must satisfy ---------------------------------------------------


@pytest.mark.parametrize("section", ["split_policy", "timestamp_sync", "safety_envelope"])
def test_a_plan_must_declare_what_the_package_checks(section):
    data = plan()
    del data[section]
    with pytest.raises(ValidationError, match=section):
        robotics.validate_instance_config(PLAN, resolve=resolver(data))


@pytest.mark.parametrize(
    ("limit", "value"),
    [
        ("max_clock_skew_ms", -1.0),
        ("max_clock_skew_ms", float("inf")),
        ("max_jitter_ms", float("nan")),
        ("max_dropped_frame_ratio", 1.0),
    ],
)
def test_sync_limits_must_be_able_to_fail(limit, value):
    with pytest.raises(ValidationError, match=limit):
        robotics.validate_experiment(changed(("timestamp_sync", limit), value))


@pytest.mark.parametrize("setting", ["simulation", "real_robot"])
@pytest.mark.parametrize("dropped", sorted(ACCOUNTING_METRICS))
def test_outcomes_need_intervention_and_stop_accounting(setting, dropped):
    data = plan()
    stage = data["evaluation_ladder"][-1]
    stage["setting"] = setting
    stage["metrics"].remove(dropped)
    data["required_metrics"].remove(dropped)
    with pytest.raises(ValidationError, match=f"must also measure.*{dropped}"):
        robotics.validate_instance_config(PLAN, resolve=resolver(data))
    # A stage that only times the policy claims no outcome, so it needs no accounting.
    stage["metrics"] = ["robotics.deadline_miss_rate"]
    data["required_metrics"] = ["robotics.control_latency_ms", "robotics.deadline_miss_rate"]
    robotics.validate_instance_config(PLAN, resolve=resolver(data))


# -- sealed holdout ----------------------------------------------------------------------


def test_plan_sealed_inputs_pins_the_protocol():
    assert robotics.plan_sealed_inputs(plan()) == [
        {
            "name": "sealed_protocol_holdout",
            "snapshot_id": "example-holdout-protocol",
            "digest": "b" * 64,
        }
    ]
    with pytest.raises(ValidationError):
        robotics.plan_sealed_inputs({})


@pytest.mark.parametrize(
    "holdout",
    [
        {"protocol_sha256": None},
        {"protocol_artifact_id": None},
        {"protocol_sha256": "xyz"},
        {"seal_waiver": "waived although pinned"},
        {"reveal_after_policy_freeze": False},
        {"protocol_artifact_id": None, "protocol_sha256": None, "seal_waiver": "  "},
        {"tasks": []},
    ],
)
def test_inconsistent_holdouts_are_refused(holdout):
    with pytest.raises(ValidationError):
        robotics.validate_experiment(plan(**holdout))


def test_read_experiment_file(tmp_path):
    path = tmp_path / "plan.json"
    raw = json.dumps(plan("DRAFT")).encode()
    path.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    assert robotics.read_experiment_file(path, digest) == plan("DRAFT")
    assert robotics.read_experiment_file(path) == plan("DRAFT")
    with pytest.raises(ValueError, match="sha256"):
        robotics.read_experiment_file(path, "0" * 64)
    with pytest.raises(ValueError, match="unreadable"):
        robotics.read_experiment_file(tmp_path / "missing.json")
    path.write_text(json.dumps(robotics.example_experiment()))
    with pytest.raises(ValueError, match="EXAMPLE"):
        robotics.read_experiment_file(path)
    path.write_bytes(b" " * (robotics.MAX_EXPERIMENT_BYTES + 1))
    with pytest.raises(ValueError, match="too large"):
        robotics.read_experiment_file(path)


# -- split policy ------------------------------------------------------------------------


def test_split_policy_parameters():
    data = plan()
    data["split_policy"]["disjoint_axes"] = list(AXES)
    policy = robotics.group_split_policy(PLAN, resolve=resolver(data))
    assert policy["kind"] == "group_disjoint"
    assert policy["disjoint_axes"] == list(AXES)
    assert policy["min_holdout_groups"] == 2
    assert policy["holdout"]["protocol_sha256"] == "b" * 64


@pytest.mark.parametrize(
    "changes",
    [
        {"allow_generated_scene_in_source_holdout": True},
        {"disjoint_axes": ("task", "scene")},
        {"disjoint_axes": ()},
        {"disjoint_axes": ("capture_session", "capture_session")},
        {"disjoint_axes": ("capture_session", "robot")},
        {"min_holdout_groups": 0},
    ],
)
def test_invalid_split_policies_are_refused(changes):
    with pytest.raises(ValidationError):
        GroupDisjointSplitPolicy(
            **{"disjoint_axes": AXES, "min_holdout_groups": 1, **copy.deepcopy(changes)}
        )


def keys(n, **changes):
    return GroupKeys(
        **{
            "item_id": f"item-{n}",
            "task": f"task-{n}",
            "scene": f"scene-{n}",
            "object_keys": (f"object-{n}",),
            "cell": f"cell-{n}",
            "capture_session": f"session-{n}",
            **changes,
        }
    )


def check(train, evaluation, holdout, axes=AXES, minimum=1):
    policy = GroupDisjointSplitPolicy(disjoint_axes=axes, min_holdout_groups=minimum)
    return check_group_disjointness(train, evaluation, holdout, policy)


def test_disjoint_splits_pass():
    report = check([keys(1)], [keys(2)], {"item-3": keys(3)})
    assert report.passed and report.zero_leakage
    assert report.checked_axes == AXES
    assert report.item_counts == {"train": 1, "eval": 1, "holdout": 1}
    assert report.holdout_group_counts == dict.fromkeys(AXES, 1)


@pytest.mark.parametrize(
    ("axis", "change"),
    [
        ("task", {"task": "shared"}),
        ("scene", {"scene": "shared"}),
        ("object", {"object_keys": ("extra", "shared")}),
        ("cell", {"cell": "shared"}),
        ("capture_session", {"capture_session": "shared"}),
    ],
)
@pytest.mark.parametrize("pair", [(0, 1), (0, 2), (1, 2)])
def test_overlap_on_each_axis_and_split_pair(axis, change, pair):
    splits = [[keys(n, **(change if n in pair else {}))] for n in range(3)]
    report = check(*splits)
    assert not report.passed and not report.zero_leakage
    names = ("train", "eval", "holdout")
    found = [(o.axis, o.left_split, o.right_split) for o in report.overlaps]
    assert (axis, names[pair[0]], names[pair[1]]) in found
    assert {item[0] for item in found} == {axis}
    if axis != "capture_session":
        others = tuple(name for name in AXES if name != axis)
        assert check(*splits, axes=others).passed


def test_generated_scene_leaks_through_its_source_session():
    generated = keys(1, source_capture_session="session-3")
    report = check([generated], [keys(2)], [keys(3)])
    assert [(o.axis, o.group) for o in report.overlaps] == [("capture_session", "session-3")]
    # Kept on the source's side of the split, it does not leak.
    assert check([keys(3), generated], [keys(2)], [keys(4)]).passed


def test_generated_scene_chain_leaks():
    first = keys(2, source_capture_session="session-3")
    second = keys(1, source_capture_session="session-2")
    for splits in (([second], [first], [keys(3)]), ([second, first], [], [keys(3)])):
        report = check(*splits)
        assert ("train", "holdout") in {(o.left_split, o.right_split) for o in report.overlaps}


def test_two_generated_scenes_of_one_unseen_source_leak():
    left = keys(1, source_capture_session="raw")
    right = keys(3, source_capture_session="raw")
    assert not check([left], [keys(2)], [right]).passed


def test_holdout_needs_enough_groups():
    report = check([keys(1)], [keys(2)], [keys(3), keys(4, cell="cell-3")], minimum=2)
    assert report.zero_leakage and not report.passed
    assert report.insufficient_holdout_axes == ("cell",)
    assert not check([keys(1)], [keys(2)], []).passed


def test_items_without_a_key_are_reported():
    report = check([keys(1, cell=None)], [keys(2)], [keys(3)])
    assert report.passed
    assert report.items_without_key == {"cell": ("item-1",)}


def test_untyped_keys_are_refused():
    with pytest.raises(TypeError):
        check([{"task": "a"}], [], [])


def test_missing_intermediate_generation_cannot_hide_leakage():
    # item-1 was generated from g1, which was generated from held-out session-3. g1 is in no split.
    second = keys(1, source_capture_session="g1")
    first = keys(9, capture_session="g1", source_capture_session="session-3")
    report = check([second], [keys(2)], [keys(3)])
    assert not report.passed and not report.zero_leakage
    assert report.overlaps == () and report.unresolved_sources == ("g1",)

    policy = GroupDisjointSplitPolicy(disjoint_axes=AXES, min_holdout_groups=1)

    def with_lineage(*lineage):
        return check_group_disjointness(
            [second], [keys(2)], [keys(3)], policy, lineage_keys=lineage
        )

    leaked = with_lineage(first)
    assert leaked.unresolved_sources == () and not leaked.passed
    assert [(o.axis, o.left_split, o.right_split) for o in leaked.overlaps] == [
        ("capture_session", "train", "holdout")
    ]
    # Lineage that ends at a capture outside every split is clean, and joins no split.
    raw = keys(8, capture_session="raw")
    clean = with_lineage(keys(9, capture_session="g1", source_capture_session="raw"), raw)
    assert clean.passed and clean.item_counts["train"] == 1
    # Without the original capture, the chain still ends at an unknown session.
    partial = with_lineage(keys(9, capture_session="g1", source_capture_session="raw"))
    assert not partial.passed and partial.unresolved_sources == ("raw",)


def test_lineage_that_only_loops_is_unresolved():
    loop = [
        keys(1, source_capture_session="session-4"),
        keys(4, source_capture_session="session-1"),
    ]
    report = check(loop, [keys(2)], [keys(3)])
    assert not report.passed and report.unresolved_sources == ("session-1", "session-4")


def test_an_item_cannot_be_its_own_source():
    with pytest.raises(ValidationError, match="must differ"):
        keys(1, capture_session="g", source_capture_session="g")


@pytest.mark.parametrize(
    "metric", sorted(set(robotics.ROBOTICS_METRIC_CATEGORIES) - OFFLINE_REPLAY_METRICS)
)
def test_offline_replay_cannot_measure_outcomes(metric):
    data = plan()
    data["evaluation_ladder"][0]["metrics"] = [metric]
    data["required_metrics"] = sorted({metric, *data["evaluation_ladder"][1]["metrics"]})
    with pytest.raises(ValidationError, match="offline_replay stage cannot measure"):
        robotics.validate_instance_config(PLAN, resolve=resolver(data))


def test_offline_replay_cannot_use_the_sealed_holdout():
    data = plan()
    data["evaluation_ladder"] = [data["evaluation_ladder"][0] | {"uses_sealed_holdout": True}]
    data["required_metrics"] = ["robotics.control_latency_ms"]
    with pytest.raises(ValidationError, match="may not use the sealed holdout"):
        robotics.validate_instance_config(PLAN, resolve=resolver(data))


def test_frozen_dict_refuses_every_change():
    frozen = FrozenDict({"a": 1})
    for change in (
        lambda: frozen.__setitem__("a", 2),
        lambda: frozen.__delitem__("a"),
        lambda: frozen.__ior__({"b": 1}),
        lambda: frozen.update(b=1),
        lambda: frozen.setdefault("b", 1),
        lambda: frozen.pop("a"),
        frozen.popitem,
        frozen.clear,
    ):
        with pytest.raises(TypeError, match="frozen"):
            change()
    assert frozen == {"a": 1} and hash(frozen) == hash(FrozenDict({"a": 1}))
    for copied in (copy.copy(frozen), copy.deepcopy(frozen), pickle.loads(pickle.dumps(frozen))):
        assert copied == frozen and type(copied) is FrozenDict


# -- scope -------------------------------------------------------------------------------


def test_only_allowed_imports():
    allowed = set(sys.stdlib_module_names) | {"pydantic", "tessera_control", "tessera_robotics"}
    sources = list(SRC.rglob("*.py"))
    assert sources
    for path in sources:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                assert node.level == 0
                names = [node.module]
            else:
                continue
            roots = {name.split(".")[0] for name in names}
            assert roots <= allowed, path
