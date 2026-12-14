"""Strict as-of admission covers every input kind, the bound plan and the fold (review 2).

H-1: public files, prior campaign outputs and unknown kinds no longer bypass the as-of check.
H-2: a bound plan's first test day and a walk-forward fold's training end bound ``as_of``.
L-1: a malformed ``available_at`` has its own code.
"""

from __future__ import annotations

import json
import sqlite3

import pytest
from campaign_runner_harness import World
from test_campaign_code_receipts import _grants_to, _spec, _stage

import tessera_control.research_experiments as research_experiments
import tessera_control.research_module_state as research_module_state
from tessera_control.availability import (
    AS_OF_AFTER_FOLD_TEST_END,
    AS_OF_AFTER_FOLD_TRAIN_END,
    AS_OF_AFTER_PLAN_TEST_START,
    AS_OF_AFTER_SEALED_WINDOW_START,
    AVAILABLE_AT_INVALID,
    INPUT_AFTER_PLAN_TEST_START,
    INPUT_KIND_REFUSED,
    INPUT_LINEAGE_UNDECLARED,
    INPUT_NOT_YET_AVAILABLE,
    PLAN_UNRESOLVABLE,
    TEST_INPUT_FEEDS_FOLD,
    AvailabilityRefused,
    _lock_window,
    check_spec_availability,
)
from tessera_control.campaign_models import parse_spec
from tessera_control.research_experiments import ExperimentBindingRefused

STRICT = ("lookahead_reidentification",)
DECLARED = b'{"available_at": "2026-01-01T00:00:00Z"}'


@pytest.fixture
def env(tmp_path):
    world = World(tmp_path)
    _grants_to(world)
    return world.env


def _db(env, campaigns=(), locks=(), manifest=DECLARED, snapshots=None):
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE snapshot_files (snapshot_id, relative_path, content)")
    connection.execute("CREATE TABLE campaigns (id, spec_json)")
    connection.execute("CREATE TABLE gate_split_locks (id, partitions_json)")
    connection.execute(
        "INSERT INTO snapshot_files VALUES (?, 'dataset-manifest.json', ?)",
        (env.snapshot_id, manifest),
    )
    connection.executemany(
        "INSERT INTO snapshot_files VALUES (?, 'dataset-manifest.json', ?)",
        list((snapshots or {}).items()),
    )
    connection.executemany("INSERT INTO campaigns VALUES (?, ?)", campaigns)
    connection.executemany("INSERT INTO gate_split_locks VALUES (?, ?)", locks)
    return connection


def _with_inputs(env, *inputs, as_of="2026-03-01T00:00:00Z", **stage_extra):
    stage = _stage(env, **stage_extra)
    stage["inputs"].extend(inputs)
    spec = _spec(env, stage)
    if as_of is not None:
        spec["as_of"] = as_of
    return parse_spec(spec)


def _artifact(campaign_id="camp_src"):
    return {
        "kind": "artifact",
        "name": "prior",
        "campaign_id": campaign_id,
        "stage": "s1",
        "output": "result",
        "sha256": "c" * 64,
    }


def _public():
    return {
        "kind": "public_artifact",
        "name": "pub",
        "files": [
            {
                "name": "prices.csv",
                "url": "https://data.example.org/prices.csv",
                "sha256": "d" * 64,
                "max_bytes": 1024,
            }
        ],
    }


def _refused(connection, spec, checks=STRICT):
    with pytest.raises(AvailabilityRefused) as refused:
        check_spec_availability(connection, spec, checks)
    return refused.value.code


def _source_json(env, *inputs, as_of):
    return _with_inputs(env, *inputs, as_of=as_of).model_dump_json(exclude_none=True)


def test_a_public_artifact_is_refused_in_strict_mode_and_allowed_otherwise(env):
    connection = _db(env)
    spec = _with_inputs(env, _public())
    assert _refused(connection, spec) == INPUT_KIND_REFUSED
    check_spec_availability(connection, spec)


def test_a_prior_output_needs_a_source_as_of_no_later_than_this_one(env):
    later = _source_json(env, as_of="2026-04-01T00:00:00Z")
    undeclared = _source_json(env, as_of=None)
    connection = _db(env, campaigns=[("camp_later", later), ("camp_none", undeclared)])
    assert _refused(connection, _with_inputs(env, _artifact("camp_later"))) == (
        INPUT_NOT_YET_AVAILABLE
    )
    # Non-strict: a later declared source is still refused; an undeclared one is allowed.
    assert _refused(connection, _with_inputs(env, _artifact("camp_later")), ()) == (
        INPUT_NOT_YET_AVAILABLE
    )
    check_spec_availability(connection, _with_inputs(env, _artifact("camp_none")))
    assert _refused(connection, _with_inputs(env, _artifact("camp_none"))) == (
        INPUT_LINEAGE_UNDECLARED
    )
    assert _refused(connection, _with_inputs(env, _artifact("camp_missing"))) == (
        INPUT_LINEAGE_UNDECLARED
    )


def test_strict_lineage_is_checked_recursively(env):
    leaky = _source_json(env, _public(), as_of="2026-02-01T00:00:00Z")
    clean = _source_json(env, as_of="2026-02-01T00:00:00Z")
    via = _source_json(env, _artifact("camp_leaky"), as_of="2026-02-15T00:00:00Z")
    connection = _db(
        env, campaigns=[("camp_leaky", leaky), ("camp_clean", clean), ("camp_via", via)]
    )
    check_spec_availability(connection, _with_inputs(env, _artifact("camp_clean")), STRICT)
    assert _refused(connection, _with_inputs(env, _artifact("camp_via"))) == INPUT_KIND_REFUSED


def test_an_unresolved_receipt_output_is_refused_in_strict_mode(env):
    item = {
        "kind": "receipt_output",
        "name": "prior",
        "campaign_id": "camp_src",
        "stage": "s1",
        "output": "result",
    }
    assert _refused(_db(env), _with_inputs(env, item)) == INPUT_KIND_REFUSED


def test_a_malformed_available_at_has_its_own_code(env):
    for manifest in (b'{"available_at": "2026-13-45T99:00:00Z"}', b'{"available_at": 5}'):
        connection = _db(env, manifest=manifest)
        assert _refused(connection, _with_inputs(env), ()) == AVAILABLE_AT_INVALID


def _fold_lock(
    train_last="2026-01-30", test_start="2026-02-02", test_last=None, lock_id="lock_fold1"
):
    policy = [
        "embargo_sessions=1",
        "key=day",
        "kind=purged_walk_forward",
        "label_horizon=1",
        f"test_end={test_start}",
        f"test_start={test_start}",
    ]
    partitions = {
        "train": {"keys": ["2026-01-02", train_last]},
        "test": {"keys": [test_start] if test_last is None else [test_start, test_last]},
        "policy": {"keys": policy},
    }
    return (lock_id, json.dumps(partitions))


def _gate(env):
    return {
        "gate_evidence": {
            "split_lock_id": "lock_fold1",
            "seed": 1,
            "metrics": [{"name": "score", "partition": "test", "unit": "ratio"}],
        },
        "metrics": [{"name": "score", "path": "data.json", "json_pointer": "/score"}],
    }


def test_a_fold_stage_refuses_an_input_available_after_its_training_end(env):
    connection = _db(
        env, locks=[_fold_lock()], manifest=b'{"available_at": "2026-02-01T00:00:00Z"}'
    )
    spec = _with_inputs(env, **_gate(env))
    # Training ends at midnight after 2026-01-30; the snapshot is known on 2026-02-01.
    assert _refused(connection, spec, ()) == AS_OF_AFTER_FOLD_TRAIN_END
    early = _db(env, locks=[_fold_lock()], manifest=b'{"available_at": "2026-01-30T22:00:00Z"}')
    check_spec_availability(early, spec, STRICT)


def test_a_bound_plan_bounds_as_of_by_its_first_test_day(env, monkeypatch):
    content = {"dates": {"start": "2026-01-01", "end": "2026-12-31", "test_dates": ["2026-02-02"]}}
    monkeypatch.setattr(
        research_module_state,
        "get_state",
        lambda connection, module_id: {
            "config": {"experiment_ref": "rexp_" + "a" * 32 + "@" + "b" * 64}
        },
    )
    monkeypatch.setattr(
        research_experiments,
        "check_experiment_binding",
        lambda connection, experiment_id, digest: {"content_json": json.dumps(content)},
    )
    connection = _db(env)
    pinned = {"module_id": "tessera.trading", "module_digest": "e" * 64}
    late = _with_inputs(env).model_copy(update=pinned)
    assert _refused(connection, late) == AS_OF_AFTER_PLAN_TEST_START
    ok = _with_inputs(env, as_of="2026-02-02T00:00:00Z").model_copy(update=pinned)
    check_spec_availability(connection, ok, STRICT)
    # Non-strict mode does not read the plan.
    check_spec_availability(connection, late)

    def superseded(connection, experiment_id, digest):
        raise ExperimentBindingRefused("experiment_superseded", "superseded")

    monkeypatch.setattr(research_experiments, "check_experiment_binding", superseded)
    assert _refused(connection, ok) == PLAN_UNRESOLVABLE


def test_a_fold_with_no_test_keys_fails_closed(env):
    """A fold whose test end cannot be read is refused, not read as unbounded."""
    lock_id, raw = _fold_lock()
    partitions = json.loads(raw)
    partitions["test"] = {"keys": []}
    connection = _db(env, locks=[(lock_id, json.dumps(partitions))])
    assert _refused(connection, _with_inputs(env, **_gate(env)), ()) == AS_OF_AFTER_FOLD_TEST_END
    with pytest.raises(AvailabilityRefused) as caught:
        _lock_window(connection, lock_id, "train")
    assert caught.value.code == AS_OF_AFTER_FOLD_TEST_END


def test_a_lock_window_reads_both_ends(env):
    days = _fold_lock(test_last="2026-02-27", lock_id="lock_days")
    stamps = _fold_lock(
        train_last="2026-01-30T15:00:00Z",
        test_start="2026-02-02T15:00:00Z",
        test_last="2026-02-27T15:00:00Z",
        lock_id="lock_stamps",
    )
    connection = _db(env, locks=[days, stamps])
    assert _lock_window(connection, "lock_days", "train") == (
        (_at("2026-01-31T00:00:00Z"), "2026-01-31T00:00:00Z"),
        (_at("2026-02-28T00:00:00Z"), "2026-02-28T00:00:00Z"),
    )
    assert _lock_window(connection, "lock_stamps", "train") == (
        (_at("2026-01-30T15:00:00Z"), "2026-01-30T15:00:00Z"),
        (_at("2026-02-27T15:00:00Z"), "2026-02-27T15:00:00Z"),
    )


def _snap(env, name, snapshot_id):
    return {
        "kind": "snapshot",
        "name": name,
        "snapshot_id": snapshot_id,
        "digest": env.snapshot_digest,
        "data_class": "public",
    }


def _manifest(available_at):
    return json.dumps({"available_at": available_at}).encode()


def _test_input_spec(env, *, declared=True):
    gate = _gate(env)
    if declared:
        gate["gate_evidence"]["test_inputs"] = ["test_cut"]
    return _with_inputs(env, _snap(env, "test_cut", "snap_test_cut"), **gate)


def _test_input_db(env, available_at):
    return _db(
        env,
        locks=[_fold_lock(test_last="2026-02-27")],
        snapshots={"snap_test_cut": _manifest(available_at)},
    )


def test_a_declared_test_input_is_admitted_up_to_the_folds_test_end(env):
    """The test end is the next midnight UTC after the lock's last ``test`` day."""
    spec = _test_input_spec(env)
    check_spec_availability(_test_input_db(env, "2026-02-27T12:00:00Z"), spec)
    check_spec_availability(_test_input_db(env, "2026-02-28T00:00:00Z"), spec)


def test_a_test_input_available_after_the_test_end_is_refused(env):
    spec = _test_input_spec(env)
    connection = _test_input_db(env, "2026-02-28T12:00:00Z")
    with pytest.raises(AvailabilityRefused) as caught:
        check_spec_availability(connection, spec)
    assert caught.value.code == AS_OF_AFTER_FOLD_TEST_END
    assert "test_cut" in str(caught.value) and "2026-02-28T00:00:00Z" in str(caught.value)


def test_a_test_input_on_a_lock_that_is_not_a_policy_fold_is_refused(env):
    lock_id, raw = _fold_lock(test_last="2026-02-27")
    partitions = json.loads(raw)
    partitions["policy"] = {"keys": ["kind=fixed"]}
    connection = _db(
        env,
        locks=[(lock_id, json.dumps(partitions))],
        snapshots={"snap_test_cut": _manifest("2026-01-15T00:00:00Z")},
    )
    assert _refused(connection, _test_input_spec(env), ()) == AS_OF_AFTER_FOLD_TEST_END


def test_the_same_input_undeclared_is_still_refused_at_the_training_end(env):
    spec = _test_input_spec(env, declared=False)
    connection = _test_input_db(env, "2026-02-27T12:00:00Z")
    assert _refused(connection, spec, ()) == AS_OF_AFTER_FOLD_TRAIN_END


def _at(text):
    from datetime import UTC, datetime

    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def _chain_spec(env):
    prep = _stage(env, "s1")
    gate = _stage(
        env,
        "s2",
        inputs=[{"kind": "stage", "name": "prep", "stage": "s1", "outputs": ["result"]}],
        **_gate(env),
    )
    spec = _spec(env, prep, gate)
    spec["as_of"] = "2026-03-01T00:00:00Z"
    return parse_spec(spec)


def test_the_fold_end_bound_reaches_a_data_prep_stage_that_feeds_the_gate_stage(env):
    """Review F-M2: a prep stage may not read a later snapshot and hand it on to the fold."""
    late = _db(env, locks=[_fold_lock()], manifest=b'{"available_at": "2026-02-01T00:00:00Z"}')
    spec = _chain_spec(env)
    with pytest.raises(AvailabilityRefused) as refused:
        check_spec_availability(late, spec, STRICT)
    assert refused.value.code == AS_OF_AFTER_FOLD_TRAIN_END
    assert "'s1'" in str(refused.value) and "feeds gate stage 's2'" in str(refused.value)
    early = _db(env, locks=[_fold_lock()], manifest=b'{"available_at": "2026-01-30T22:00:00Z"}')
    check_spec_availability(early, spec, STRICT)


def _lock_set_gate():
    gate = _gate(None)
    del gate["gate_evidence"]["split_lock_id"]
    gate["gate_evidence"]["split_lock_ids"] = ["lock_fold1", "lock_fold2"]
    return gate


def _lock_set_db(env, available_at):
    return _db(
        env,
        locks=[
            _fold_lock(test_last="2026-02-27", lock_id="lock_fold1"),
            _fold_lock(
                train_last="2026-02-25",
                test_start="2026-03-02",
                test_last="2026-03-27",
                lock_id="lock_fold2",
            ),
        ],
        manifest=_manifest(available_at),
    )


def test_a_lock_set_stage_raw_inputs_are_capped_at_the_first_test_day(env):
    """12.1 row 4 (review F2-M1): the aggregating stage's raw inputs stop at the first test
    day of its locks, not the latest test end; it reads fold outputs through stage inputs."""
    spec = _with_inputs(env, as_of="2026-04-01T00:00:00Z", **_lock_set_gate())
    check_spec_availability(_lock_set_db(env, "2026-02-02T00:00:00Z"), spec)
    for late in ("2026-02-02T00:00:01Z", "2026-03-28T00:00:00Z"):
        with pytest.raises(AvailabilityRefused) as caught:
            check_spec_availability(_lock_set_db(env, late), spec)
        assert caught.value.code == AS_OF_AFTER_FOLD_TEST_END
        assert "2026-02-02T00:00:00Z" in str(caught.value)


def test_a_lock_set_stage_with_only_stage_inputs_passes_after_the_first_test_day(env):
    """Review F2-M1: fold outputs reach the aggregator; a raw test-period read does not."""
    fold = _stage(env, "s1", **_gate(env))
    agg = _stage(env, "s2", inputs=_feeds("s1"), **_lock_set_gate())
    db = _lock_set_db(env, "2026-01-15T00:00:00Z")
    db.execute(
        "INSERT INTO snapshot_files VALUES ('snap_raw', 'dataset-manifest.json', ?)",
        (_manifest("2026-02-10T00:00:00Z"),),
    )
    check_spec_availability(db, _as_spec(fold, agg), STRICT)
    agg["inputs"].append(_snap(env, "raw", "snap_raw"))
    with pytest.raises(AvailabilityRefused) as caught:
        check_spec_availability(db, _as_spec(fold, agg), STRICT)
    assert caught.value.code == AS_OF_AFTER_FOLD_TEST_END
    assert "'raw'" in str(caught.value)


def test_a_stage_feeding_only_the_lock_set_stage_takes_its_bound(env):
    prep = _stage(env, "s1")
    agg = _stage(
        env,
        "s2",
        inputs=[{"kind": "stage", "name": "prep", "stage": "s1", "outputs": ["result"]}],
        **_lock_set_gate(),
    )
    raw = _spec(env, prep, agg)
    raw["as_of"] = "2026-04-01T00:00:00Z"
    spec = parse_spec(raw)
    check_spec_availability(_lock_set_db(env, "2026-02-02T00:00:00Z"), spec)
    with pytest.raises(AvailabilityRefused) as caught:
        check_spec_availability(_lock_set_db(env, "2026-03-28T00:00:00Z"), spec)
    assert caught.value.code == AS_OF_AFTER_FOLD_TEST_END
    assert "'s1'" in str(caught.value) and "feeds gate stage 's2'" in str(caught.value)


def test_a_lock_set_with_a_lock_that_is_not_a_policy_fold_is_refused(env):
    lock_id, raw = _fold_lock(test_last="2026-02-27", lock_id="lock_fold2")
    partitions = json.loads(raw)
    partitions["policy"] = {"keys": ["kind=fixed"]}
    connection = _db(
        env,
        locks=[_fold_lock(), (lock_id, json.dumps(partitions))],
        manifest=_manifest("2026-01-15T00:00:00Z"),
    )
    spec = _with_inputs(env, **_lock_set_gate())
    assert _refused(connection, spec, ()) == AS_OF_AFTER_FOLD_TEST_END


def _feeds(stage):
    return [{"kind": "stage", "name": f"from_{stage}", "stage": stage, "outputs": ["result"]}]


def _fold_with_test_cut(env, key="s1"):
    gate = _gate(env)
    gate["gate_evidence"]["test_inputs"] = ["test_cut"]
    stage = _stage(env, key, **gate)
    stage["inputs"].append(_snap(env, "test_cut", "snap_test_cut"))
    return stage


def _two_fold_db(env):
    return _db(
        env,
        locks=[
            _fold_lock(test_last="2026-02-27", lock_id="lock_fold1"),
            _fold_lock(
                train_last="2026-02-25",
                test_start="2026-03-02",
                test_last="2026-03-27",
                lock_id="lock_fold2",
            ),
        ],
        snapshots={"snap_test_cut": _manifest("2026-02-27T12:00:00Z")},
    )


def _as_spec(*stages, as_of="2026-04-01T00:00:00Z"):
    raw = _spec(None, *stages)
    raw["as_of"] = as_of
    return parse_spec(raw)


def _second_fold(env, key, upstream):
    gate = _gate(env)
    gate["gate_evidence"]["split_lock_id"] = "lock_fold2"
    return _stage(env, key, inputs=_feeds(upstream), **gate)


def test_a_stage_with_test_inputs_cannot_feed_another_fold_stage(env):
    """12.1 rule 2: fold 1's test rows must not reach fold 2's stage through an output."""
    direct = _as_spec(_fold_with_test_cut(env), _second_fold(env, "s2", "s1"))
    with pytest.raises(AvailabilityRefused) as caught:
        check_spec_availability(_two_fold_db(env), direct)
    assert caught.value.code == TEST_INPUT_FEEDS_FOLD
    assert "'s1'" in str(caught.value) and "'s2'" in str(caught.value)
    # Through one intermediate stage with no lock, and in strict mode too.
    middle = _stage(env, "s2", inputs=_feeds("s1"))
    indirect = _as_spec(_fold_with_test_cut(env), middle, _second_fold(env, "s3", "s2"))
    with pytest.raises(AvailabilityRefused) as caught:
        check_spec_availability(_two_fold_db(env), indirect, STRICT)
    assert caught.value.code == TEST_INPUT_FEEDS_FOLD
    assert "'s1'" in str(caught.value) and "'s3'" in str(caught.value)


def test_a_stage_with_test_inputs_may_feed_the_lock_set_stage(env):
    agg = _stage(env, "s2", inputs=_feeds("s1"), **_lock_set_gate())
    spec = _as_spec(_fold_with_test_cut(env), agg)
    check_spec_availability(_two_fold_db(env), spec)


def test_a_stage_with_test_inputs_may_feed_a_stage_with_no_lock(env):
    report = _stage(env, "s2", inputs=_feeds("s1"))
    spec = _as_spec(_fold_with_test_cut(env), report)
    check_spec_availability(_two_fold_db(env), spec)


def test_a_stage_that_feeds_no_fold_stage_keeps_only_the_as_of_bound(env):
    other = _stage(env, "s0")
    gate = _stage(env, "s2", **_gate(env))
    spec = _spec(env, other, gate)
    spec["as_of"] = "2026-03-01T00:00:00Z"
    # s2 reads the same late snapshot, so the gate stage itself is refused; s0 alone is not.
    only_other = _spec(env, other)
    only_other["as_of"] = "2026-03-01T00:00:00Z"
    late = _db(env, locks=[_fold_lock()], manifest=b'{"available_at": "2026-02-01T00:00:00Z"}')
    check_spec_availability(late, parse_spec(only_other), STRICT)
    with pytest.raises(AvailabilityRefused):
        check_spec_availability(late, parse_spec(spec), STRICT)


REF = "rexp_" + "a" * 32 + "@" + "b" * 64


def _bind_plan(monkeypatch, policy, test_dates=()):
    from types import SimpleNamespace

    import tessera_control.research_modules as research_modules
    import tessera_control.research_split_checks as split_checks

    content = {"dates": {"start": "2020-01-01", "end": "2030-12-31", "test_dates": test_dates}}
    monkeypatch.setattr(
        research_module_state,
        "get_state",
        lambda connection, module_id: {
            "config": {"experiment_ref": "rexp_" + "a" * 32 + "@" + "b" * 64}
        },
    )
    monkeypatch.setattr(
        research_experiments,
        "check_experiment_binding",
        lambda connection, experiment_id, digest: {"content_json": json.dumps(content)},
    )
    target = SimpleNamespace(split_policy=lambda config, resolve: {})
    monkeypatch.setattr(
        research_modules, "get_module", lambda module_id: SimpleNamespace(target=target)
    )
    monkeypatch.setattr(split_checks, "declared_split_policy", policy)


PINNED = {"module_id": "tessera.trading", "module_digest": "e" * 64}
SEALED = ("2029-01-01", "2029-12-31")


def _policy(**extra):
    policy = {"test_years": [2027, 2026, 2028], "holdout_window": SEALED}
    policy.update(extra)
    return lambda connection, module_id: policy


def _strict(env, *inputs, as_of):
    return _with_inputs(env, *inputs, as_of=as_of).model_copy(update=PINNED)


def test_as_of_is_bounded_by_the_sealed_window_when_test_years_are_declared(env, monkeypatch):
    """Review F-M2, then change plan 12.1 rule 3: the Trading plan names test years and a
    sealed window; with that split policy declared, as_of is bounded by the sealed window."""
    _bind_plan(monkeypatch, _policy())
    connection = _db(env)
    late = _strict(env, as_of="2029-01-01T00:00:01Z")
    assert _refused(connection, late) == AS_OF_AFTER_SEALED_WINDOW_START
    # Past the first declared test year is no longer refused by as_of alone.
    check_spec_availability(connection, _strict(env, as_of="2026-03-01T00:00:00Z"), STRICT)


def test_as_of_may_reach_the_sealed_windows_first_day_when_a_split_policy_is_declared(
    env, monkeypatch
):
    _bind_plan(monkeypatch, _policy())
    spec = _strict(env, as_of="2029-01-01T00:00:00Z")
    check_spec_availability(_db(env), spec, STRICT)


def test_as_of_inside_the_sealed_window_is_refused(env, monkeypatch):
    _bind_plan(monkeypatch, _policy())
    spec = _strict(env, as_of="2029-06-01T00:00:00Z")
    assert _refused(_db(env), spec) == AS_OF_AFTER_SEALED_WINDOW_START


def test_a_stage_with_no_lock_cannot_hold_an_input_after_the_first_test_day(env, monkeypatch):
    """12.1, row 5: a stage with no fold bound is capped by the plan's first test day."""
    _bind_plan(monkeypatch, _policy())
    spec = _strict(env, as_of="2029-01-01T00:00:00Z")
    late = _db(env, manifest=b'{"available_at": "2026-01-01T00:00:01Z"}')
    assert _refused(late, spec) == INPUT_AFTER_PLAN_TEST_START
    at_cap = _db(env, manifest=b'{"available_at": "2026-01-01T00:00:00Z"}')
    check_spec_availability(at_cap, spec, STRICT)
    # Row 5 is strict-only.
    check_spec_availability(late, spec)


def test_a_strict_module_without_a_split_policy_keeps_the_first_test_day_bound(env, monkeypatch):
    import types

    import tessera_control.research_modules as research_modules

    _bind_plan(monkeypatch, _policy(), test_dates=["2026-02-02"])
    no_hook = types.SimpleNamespace(target=types.SimpleNamespace())
    monkeypatch.setattr(research_modules, "get_module", lambda module_id: no_hook)
    connection = _db(env, manifest=b'{"available_at": "2026-02-01T00:00:00Z"}')
    late = _strict(env, as_of="2026-02-02T00:00:01Z")
    assert _refused(connection, late) == AS_OF_AFTER_PLAN_TEST_START
    # No cap on stages with no lock: the input's own date passes up to as_of.
    check_spec_availability(connection, _strict(env, as_of="2026-02-02T00:00:00Z"), STRICT)


@pytest.mark.parametrize("window", [None, (), ("not-a-day", "2029-12-31"), (20290101, 1)])
def test_a_policy_without_a_sealed_window_fails_closed(env, monkeypatch, window):
    policy = {"test_years": [2026]}
    if window is not None:
        policy["holdout_window"] = window
    _bind_plan(monkeypatch, lambda connection, module_id: policy)
    spec = _strict(env, as_of="2026-01-01T00:00:00Z")
    assert _refused(_db(env), spec) == PLAN_UNRESOLVABLE


def test_a_plan_whose_split_policy_cannot_be_read_is_refused_not_skipped(env, monkeypatch):
    from tessera_control.research_split_checks import _fail

    def unreadable(connection, module_id):
        raise _fail("split_policy_unavailable", "no plan")

    _bind_plan(monkeypatch, unreadable)
    pinned = {"module_id": "tessera.trading", "module_digest": "e" * 64}
    spec = _with_inputs(env, as_of="2026-01-01T00:00:00Z").model_copy(update=pinned)
    assert _refused(_db(env), spec) == PLAN_UNRESOLVABLE


def test_a_gate_stage_with_an_unregistered_module_is_refused_not_skipped(env, monkeypatch):
    """Review R-10: with a gate stage bound, a module whose split policy hook cannot be found
    leaves no declared bound; that is refused, not read as "declares nothing"."""
    import tessera_control.research_modules as research_modules

    _bind_plan(monkeypatch, lambda connection, module_id: {"test_years": [2027]})

    def unregistered(module_id):
        raise KeyError(module_id)

    monkeypatch.setattr(research_modules, "get_module", unregistered)
    pinned = {"module_id": "tessera.trading", "module_digest": "e" * 64}
    early = b'{"available_at": "2025-12-01T00:00:00Z"}'
    gate = _with_inputs(env, as_of="2026-01-01T00:00:00Z", **_gate(env)).model_copy(update=pinned)
    assert _refused(_db(env, locks=[_fold_lock()], manifest=early), gate) == PLAN_UNRESOLVABLE
    # Without a gate stage an unregistered module still declares nothing.
    plain = _with_inputs(env, as_of="2026-01-01T00:00:00Z").model_copy(update=pinned)
    check_spec_availability(_db(env, manifest=early), plain, STRICT)


def test_a_fold_stage_whose_split_lock_is_missing_is_refused(env):
    """Review R-11: a gate stage naming a lock that is not stored has no readable fold end;
    the as-of check refuses it on its own instead of leaving the inputs unbound."""
    early = b'{"available_at": "2025-12-01T00:00:00Z"}'
    spec = _with_inputs(env, **_gate(env))
    assert _refused(_db(env, manifest=early), spec, ()) == PLAN_UNRESOLVABLE
    no_tables = sqlite3.connect(":memory:")
    no_tables.execute("CREATE TABLE snapshot_files (snapshot_id, relative_path, content)")
    no_tables.execute(
        "INSERT INTO snapshot_files VALUES (?, 'dataset-manifest.json', ?)",
        (env.snapshot_id, early),
    )
    assert _refused(no_tables, spec, ()) == PLAN_UNRESOLVABLE


def _holdout_names_training_input(env):
    stage = _stage(env, "s2", **_gate(env))
    stage["inputs"][0]["data_class"] = "private_derived"
    stage["evaluation"] = {
        "final": True,
        "holdout": {
            "input": "code",
            "partition_digest": env.snapshot_digest,
            "claim_scope": "final",
        },
    }
    spec = _spec(env, stage)
    spec["as_of"] = "2026-03-01T00:00:00Z"
    return parse_spec(spec)


def test_a_holdout_claim_on_a_training_input_does_not_escape_the_fold_end_bound(env):
    """Review R-6: the input exempt from the fold-end bound was whatever the stage's own
    ``evaluation.holdout.input`` named. Naming the fold's training input there must not lift
    the bound off it: nothing is exempt."""
    late = _db(env, locks=[_fold_lock()], manifest=b'{"available_at": "2026-02-01T00:00:00Z"}')
    assert _refused(late, _holdout_names_training_input(env), ()) == AS_OF_AFTER_FOLD_TRAIN_END


def _pin_holdout(monkeypatch, pin):
    import tessera_control.research_split_checks as split_checks

    monkeypatch.setattr(
        split_checks,
        "declared_split_policy",
        lambda connection, module_id: {"test_years": [2026], "holdout_snapshot": pin},
    )


def test_a_fold_stage_naming_the_plan_pinned_holdout_stays_bound(env, monkeypatch):
    """Gate-v2 E4: there is no fold-end exemption. Even when the stage's holdout input is
    exactly the snapshot the locked plan pins, a fold-bound stage stays bound by its training
    end; the sealed snapshot is governed by ``campaign_holdout`` instead."""
    late = _db(env, locks=[_fold_lock()], manifest=b'{"available_at": "2026-02-01T00:00:00Z"}')
    pinned = {"module_id": "tessera.trading", "module_digest": "e" * 64}
    spec = _holdout_names_training_input(env).model_copy(update=pinned)
    _pin_holdout(monkeypatch, (env.snapshot_id, env.snapshot_digest))
    assert _refused(late, spec, ()) == AS_OF_AFTER_FOLD_TRAIN_END


def test_a_holdout_cannot_name_a_stage_output(env):
    """Review R-6: a holdout must name a snapshot or artifact input; a stage output named as
    the holdout is refused by the spec model."""
    prep = _stage(env, "s1")
    gate = _stage(
        env,
        "s2",
        inputs=[{"kind": "stage", "name": "prep", "stage": "s1", "outputs": ["result"]}],
        **_gate(env),
    )
    gate["evaluation"] = {
        "final": True,
        "holdout": {
            "input": "prep",
            "partition_digest": env.snapshot_digest,
            "claim_scope": "final",
        },
    }
    with pytest.raises(ValueError, match="must name a snapshot or artifact input"):
        parse_spec(_spec(env, prep, gate))


def test_the_plans_holdout_snapshot_pin_is_read_strictly():
    """Review R-6: the pin is a snapshot reference (id and digest). Absent is no pin; a
    malformed one fails closed rather than being read as absent."""
    from tessera_control.research_split_checks import RequiredCheckRefused, _holdout_snapshot_pin

    assert _holdout_snapshot_pin(None) is None
    assert _holdout_snapshot_pin({"snapshot_id": "snap_x", "digest": "a" * 64}) == (
        "snap_x",
        "a" * 64,
    )
    for bad in ({"snapshot_id": "snap_x"}, {"snapshot_id": "", "digest": "a" * 64}, "snap_x"):
        with pytest.raises(RequiredCheckRefused):
            _holdout_snapshot_pin(bad)


def _walk_forward_lock(lock_id, *, train_first, train_last, test_start, test_last):
    lock_id, raw = _fold_lock(
        train_last=train_last, test_start=test_start, test_last=test_last, lock_id=lock_id
    )
    partitions = json.loads(raw)
    partitions["train"] = {"keys": [train_first, train_last]}
    return (lock_id, json.dumps(partitions))


def _walk_forward_fold(env, key, lock_id, train_cut, test_cut):
    gate = _gate(env)
    gate["gate_evidence"]["split_lock_id"] = lock_id
    gate["gate_evidence"]["test_inputs"] = [test_cut]
    stage = _stage(env, key, **gate)
    stage["inputs"].extend(
        [_snap(env, train_cut, f"snap_{train_cut}"), _snap(env, test_cut, f"snap_{test_cut}")]
    )
    return stage


def _two_fold_walk_forward(env, monkeypatch, *, fold_b=None, extra_stages=(), snapshots=None):
    """Two consecutive declared test years and a sealed window after them; each fold has a
    training cut available at its training end and a test cut available at its test end."""
    policy = {"test_years": [2026, 2027], "holdout_window": ("2028-01-01", "2028-12-31")}
    _bind_plan(monkeypatch, lambda connection, module_id: policy)
    connection = _db(
        env,
        locks=[
            _walk_forward_lock(
                "lock_a",
                train_first="2020-01-02",
                train_last="2025-12-24",
                test_start="2026-01-02",
                test_last="2026-12-31",
            ),
            _walk_forward_lock(
                "lock_b",
                train_first="2020-01-02",
                train_last="2026-12-24",
                test_start="2027-01-04",
                test_last="2027-12-31",
            ),
        ],
        manifest=_manifest("2025-06-01T00:00:00Z"),
        snapshots={
            "snap_train_a": _manifest("2025-12-24T12:00:00Z"),
            "snap_test_a": _manifest("2026-12-31T12:00:00Z"),
            "snap_train_b": _manifest("2026-12-24T12:00:00Z"),
            "snap_test_b": _manifest("2027-12-31T12:00:00Z"),
            **(snapshots or {}),
        },
    )
    aggregate = _stage(
        env,
        "aggregate",
        inputs=_feeds("fold_a") + _feeds("fold_b"),
        **_lock_set_gate(),
    )
    aggregate["gate_evidence"]["split_lock_ids"] = ["lock_a", "lock_b"]
    stages = (
        _walk_forward_fold(env, "fold_a", "lock_a", "train_a", "test_a"),
        fold_b or _walk_forward_fold(env, "fold_b", "lock_b", "train_b", "test_b"),
        aggregate,
        *extra_stages,
    )
    raw = _spec(env, *stages)
    raw["as_of"] = "2028-01-01T00:00:00Z"
    return connection, parse_spec(raw).model_copy(update=PINNED)


def test_g0_an_honest_two_fold_walk_forward_is_admitted(env, monkeypatch):
    """G-0: refused before the per-stage bounds; see the change plan, sections 7 and 12.1."""
    connection, spec = _two_fold_walk_forward(env, monkeypatch)
    check_spec_availability(connection, spec, STRICT)


def test_g0_the_second_folds_test_cut_as_its_training_input_is_refused(env, monkeypatch):
    """The second fold reads its own test cut without declaring it as a test input."""
    fold_b = _walk_forward_fold(env, "fold_b", "lock_b", "train_b", "test_b")
    del fold_b["gate_evidence"]["test_inputs"]
    connection, spec = _two_fold_walk_forward(env, monkeypatch, fold_b=fold_b)
    assert _refused(connection, spec) == AS_OF_AFTER_FOLD_TRAIN_END


def test_g0_a_test_cut_on_a_stage_with_no_lock_is_refused(env, monkeypatch):
    """A further stage with no lock, feeding nothing, holds the first fold's test cut."""
    loose = _stage(env, "loose")
    loose["inputs"].append(_snap(env, "test_a", "snap_test_a"))
    connection, spec = _two_fold_walk_forward(env, monkeypatch, extra_stages=(loose,))
    assert _refused(connection, spec) == INPUT_AFTER_PLAN_TEST_START


def test_a_fold_without_a_declared_tail_keeps_the_test_end_refusal(env):
    """Fold-cut honesty: a lock whose policy declares no test-input tail admits no test input
    past the test end, however briefly (one second here)."""
    lock_id, raw = _fold_lock(test_last="2026-02-27")
    assert not any(key.startswith("test_input_tail") for key in json.loads(raw)["policy"]["keys"])
    spec = _test_input_spec(env)
    with pytest.raises(AvailabilityRefused) as caught:
        check_spec_availability(_test_input_db(env, "2026-02-28T00:00:01Z"), spec)
    assert caught.value.code == AS_OF_AFTER_FOLD_TEST_END
