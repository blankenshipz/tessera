"""The ``purged_walk_forward`` required check verifies a campaign's split-lock evidence
(ADR 0192 section 3; platform patch 1). Synthetic fixtures only."""

from __future__ import annotations

import json
import uuid
from datetime import date, timedelta

import pytest
from campaign_runner_harness import World
from synthetic_module_fixture import synthetic, synthetic_plan_content
from test_campaign_code_receipts import _grants_to, _spec, _stage

from tessera_control import availability
from tessera_control.evaluation_models import reset_metric_categories
from tessera_control.research_checks import (
    REQUIRED_CHECK_FAILED,
    RequiredCheckRefused,
    check_required_checks,
)
from tessera_control.research_modules import (
    register_module,
    reset_modules,
    stamp_registered_config,
)
from tessera_control.split_policy import purged_walk_forward
from tessera_control.store import _connect, canonical_digest, utc_now

NOW = "2026-11-25T00:00:00Z"
# The tests' plan declares embargo_sessions=3 and label_horizon_sessions=1, walk-forward days
# 2004-01-01..2006-12-31 with test year 2005, and a sealed window of 2007.
DAYS = [
    (date(2004, 1, 1) + timedelta(days=n)).isoformat()
    for n in range(4 * 366)
    if (date(2004, 1, 1) + timedelta(days=n)).weekday() < 5
]
PLAN = {
    "walk_forward": {"start": "2004-01-01", "end": "2006-12-31", "test_years": [2005]},
    "sealed_holdout": {"start": "2007-01-01", "end": "2007-12-31"},
}

# The sealed holdout every fold shares, clear of any embargo of up to four sessions.
SEALED = [d for d in DAYS if "2007-01-08" <= d <= "2007-12-31"]


@pytest.fixture(autouse=True)
def _clean():
    reset_modules()
    reset_metric_categories()
    yield
    reset_modules()
    reset_metric_categories()


def _world(tmp_path):
    world = World(tmp_path)
    _grants_to(world)
    return world


def _fold(embargo=3, horizon=1, year=2005, holdout=True, days=DAYS):
    built = purged_walk_forward(
        days,
        test_start=f"{year}-01-01",
        test_end=f"{year}-12-31",
        embargo_sessions=embargo,
        label_horizon=horizon,
    )
    parts = {name: list(part.keys) for name, part in built.partitions().items()}
    if holdout:
        # One sealed holdout for every fold (R-9): the sealed window after the last fold's
        # embargo, which takes the first sessions of 2007.
        parts["holdout"] = SEALED
    return parts


def _lock(env, partitions) -> str:
    """A lock row and members exactly as ``create_split_lock`` stores them."""
    lock_id = "split_lock_" + uuid.uuid4().hex
    digests, summary, members = {}, [], []
    for name in sorted(partitions):
        keys = sorted(partitions[name])
        digests[name] = canonical_digest({"partition": name, "members": [[k, None] for k in keys]})
        summary.append(
            {"name": name, "member_count": len(keys), "group_count": 0, "digest": digests[name]}
        )
        members.extend((lock_id, name, key) for key in keys)
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        connection.execute("BEGIN")
        connection.execute(
            """INSERT INTO gate_split_locks (id,project_id,name,membership_digest,partitions_json,
            member_count,created_at,created_by_principal_id) VALUES (?,?,?,?,?,?,?,?)""",
            (
                lock_id,
                env.project["id"],
                "fold",
                canonical_digest({"version": 1, "partitions": digests}),
                json.dumps(summary),
                len(members),
                utc_now(),
                env.owner["id"],
            ),
        )
        connection.executemany(
            "INSERT INTO gate_split_lock_members (lock_id,partition,member_key) VALUES (?,?,?)",
            members,
        )
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()
    return lock_id


def _locked(env, kind, content) -> tuple[str, str]:
    """A locked experiment version (governance is tested elsewhere)."""
    experiment_id = "rexp_" + uuid.uuid4().hex
    body = {"kind": kind, "extensions": {}, **content}
    digest = canonical_digest(body)
    env.execute(
        "INSERT INTO experiment_definitions VALUES (?,?,?,?,?,?)",
        experiment_id,
        kind,
        "t",
        "org_local",
        NOW,
        "p",
    )
    env.execute(
        """INSERT INTO experiment_definition_versions
        (id, experiment_id, version, status, content_json, content_digest, proposal_digest,
         created_at, created_by, created_org_id, decided_at)
        VALUES (?,?,1,'locked',?,?,?,?,?,?,?)""",
        "rexver_" + uuid.uuid4().hex,
        experiment_id,
        json.dumps(body, sort_keys=True),
        digest,
        digest,
        NOW,
        "p",
        "org_local",
        NOW,
    )
    return experiment_id, digest


def _enable_synthetic(env, **plan_changes):
    """Register Synthetic, lock its plan, and enable it with that plan as its config."""
    from tessera_control.research_module_state import validate_module_config

    module = synthetic()
    recorded = register_module(module)
    plan_changes = {**PLAN, **plan_changes}
    kill = [{"metric": "synthetic.net_sharpe", "comparison": "le", "threshold": 0}]
    plan, plan_digest = _locked(
        env,
        "plan",
        {
            "kill_conditions": kill,
            "extensions": {"synthetic": synthetic_plan_content(**plan_changes)},
        },
    )
    config = {"experiment_ref": f"{plan}@{plan_digest}"}
    _, config_digest = validate_module_config(module.config_model(), config)
    stamp_registered_config("tessera.synthetic", config_digest)
    env.execute(
        """INSERT INTO research_module_state (module_id, enabled, module_version, module_digest,
        config_json, config_digest, revision, updated_at, updated_by)
        VALUES ('tessera.synthetic', 1, ?, ?, ?, ?, 1, ?, 'test')""",
        recorded.manifest.module_version,
        recorded.digest,
        json.dumps(config),
        config_digest,
        NOW,
    )
    return recorded, config_digest, (plan, plan_digest)


def _ns(lock_ids, module_id="tessera.synthetic", partition="test"):
    """A spec stub: a string is a single-lock stage, a list is a stage naming a lock set."""
    from types import SimpleNamespace as NS

    def gate(lock):
        metrics = [NS(name="example.metric", partition=partition, unit="ratio")]
        if isinstance(lock, list):
            return NS(
                split_lock_id=None, split_lock_ids=lock, lock_ids=tuple(lock), metrics=metrics
            )
        return NS(split_lock_id=lock, split_lock_ids=None, lock_ids=(lock,), metrics=metrics)

    return NS(
        module_id=module_id,
        experiments=[],
        stages=[NS(key=f"s{i}", gate_evidence=gate(lock)) for i, lock in enumerate(lock_ids)],
    )


def _reason(env, spec):
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        with pytest.raises(RequiredCheckRefused) as refused:
            check_required_checks(connection, spec, ("purged_walk_forward",))
    finally:
        connection.close()
    assert refused.value.code == REQUIRED_CHECK_FAILED
    assert refused.value.check == "purged_walk_forward"
    return str(refused.value).split(": ")[2]


def _passes(env, spec):
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        check_required_checks(connection, spec, ("purged_walk_forward",))
    finally:
        connection.close()


def test_a_policy_built_fold_with_the_declared_embargo_passes(tmp_path):
    env = _world(tmp_path).env
    _enable_synthetic(env)
    _passes(env, _ns([_lock(env, _fold())]))
    # A longer embargo than declared is stricter, so it passes too.
    _passes(env, _ns([_lock(env, _fold(embargo=5, horizon=2))]))
    # The sealed holdout is the plan's window, strictly after the fold and its embargo.
    assert "holdout" in _fold()


def test_missing_or_malformed_evidence_fails_closed(tmp_path):
    env = _world(tmp_path).env
    assert _reason(env, _ns([])) == "split_evidence_missing"
    # No registered/enabled module declaring a policy: refused, never assumed.
    assert _reason(env, _ns([_lock(env, _fold())])) == "split_policy_unavailable"
    _enable_synthetic(env)
    assert _reason(env, _ns(["split_lock_nope"])) == "split_lock_missing"
    # A lock whose stored members were altered after locking no longer reproduces its digest.
    altered = _lock(env, _fold(embargo=6))
    env.execute(
        "DELETE FROM gate_split_lock_members WHERE lock_id=? AND partition='embargo'", altered
    )
    assert _reason(env, _ns([altered])) == "split_lock_missing"
    # A hand-made bag of partitions without the policy record is not walk-forward evidence.
    bare = {k: v for k, v in _fold().items() if k != "policy"}
    bare_lock = _lock(env, bare)
    assert _reason(env, _ns([bare_lock])) == "split_lock_malformed"
    # A plain holdout lock (the ADR 0049 shape) is not either.
    assert _reason(env, _ns([_lock(env, {"train": DAYS[:10], "test": DAYS[10:20]})])) == (
        "split_lock_malformed"
    )
    # Dropping the embargo set while keeping the policy record: the rebuild refuses it.
    dropped = {k: v for k, v in _fold().items() if k != "embargo"}
    assert _reason(env, _ns([_lock(env, dropped)])) == "split_lock_malformed"
    # One good and one bad lock: every gate stage must pass.
    assert _reason(env, _ns([_lock(env, _fold(embargo=4)), bare_lock])) == ("split_lock_malformed")


def test_train_test_overlap_is_refused(tmp_path):
    env = _world(tmp_path).env
    _enable_synthetic(env)
    fold = _fold()
    leaked = fold | {"train": sorted(fold["train"] + fold["test"][:2])}
    assert _reason(env, _ns([_lock(env, leaked)])) == "train_test_overlap"
    # Training on embargoed sessions (after the test window, no shared key) is overlap too.
    unembargoed = fold | {"train": sorted(fold["train"] + fold["embargo"])}
    unembargoed.pop("embargo")
    assert _reason(env, _ns([_lock(env, unembargoed)])) == "train_test_overlap"
    # Training on the embargo just before the test window (no shared key, every train key
    # before the test) is caught by the rebuild: the membership is not what the policy builds.
    pre = [d for d in fold["embargo"] if d < "2005-01-01"]
    assert pre
    sneaked = fold | {
        "train": sorted(fold["train"] + pre),
        "embargo": [d for d in fold["embargo"] if d not in pre],
    }
    assert _reason(env, _ns([_lock(env, sneaked)])) == "split_lock_malformed"


def test_an_embargo_shorter_than_the_declared_horizon_is_refused(tmp_path):
    env = _world(tmp_path).env
    _enable_synthetic(env)
    assert _reason(env, _ns([_lock(env, _fold(embargo=2))])) == "embargo_too_short"
    assert _reason(env, _ns([_lock(env, _fold(embargo=0, horizon=0))])) == "embargo_too_short"


def test_the_declared_horizon_comes_from_the_module_plan(tmp_path):
    """A plan declaring a longer horizon refuses the lock that passed under the shorter one."""
    env = _world(tmp_path).env
    _enable_synthetic(env, label_horizon_sessions=5, embargo_sessions=5)
    assert _reason(env, _ns([_lock(env, _fold())])) == "embargo_too_short"
    _passes(env, _ns([_lock(env, _fold(embargo=5, horizon=5))]))


def test_a_holdout_inside_or_overlapping_the_fold_is_a_leak(tmp_path):
    env = _world(tmp_path).env
    _enable_synthetic(env)
    fold = _fold()
    shared = fold | {"holdout": fold["test"][-3:]}
    assert _reason(env, _ns([_lock(env, shared)])) == "holdout_leak"
    earlier = fold | {"holdout": [d for d in DAYS if d < "2004-02-01"]}
    assert _reason(env, _ns([_lock(env, earlier)])) == "holdout_leak"
    inside_embargo = fold | {"holdout": [d for d in DAYS if "2006-01-01" <= d <= "2006-01-03"]}
    assert _reason(env, _ns([_lock(env, inside_embargo)])) == "holdout_leak"


def test_a_lock_without_a_sealed_holdout_is_refused(tmp_path):
    """Review F-M1(a): the holdout is required, not optional."""
    env = _world(tmp_path).env
    _enable_synthetic(env)
    assert _reason(env, _ns([_lock(env, _fold(holdout=False))])) == "holdout_missing"


def test_a_holdout_outside_the_plans_sealed_window_is_refused(tmp_path):
    env = _world(tmp_path).env
    _enable_synthetic(env)
    fold = _fold()
    wide = fold | {"holdout": [d for d in DAYS if d >= "2006-06-01"]}
    assert _reason(env, _ns([_lock(env, wide)])) == "holdout_outside_plan"


def test_every_plan_test_year_needs_exactly_one_lock(tmp_path):
    """Review F-M1(b): one trivial fold does not satisfy a plan with several test years."""
    env = _world(tmp_path).env
    two = {"test_years": [2005, 2006]}
    _enable_synthetic(env, walk_forward={**PLAN["walk_forward"], **two})
    first, second = _lock(env, _fold(year=2005)), _lock(env, _fold(year=2006))
    assert _reason(env, _ns([first])) == "fold_year_missing"
    _passes(env, _ns([first, second]))
    assert _reason(env, _ns([first, _lock(env, _fold(year=2005, embargo=4))])) == (
        "fold_year_duplicated"
    )


def _two_years(env):
    """Synthetic enabled with test years 2005 and 2006, and one fold lock for each."""
    two = {"test_years": [2005, 2006]}
    _enable_synthetic(env, walk_forward={**PLAN["walk_forward"], **two})
    return sorted([_lock(env, _fold(year=2005)), _lock(env, _fold(year=2006))])


def test_a_stage_naming_every_fold_lock_is_admitted(tmp_path):
    env = _world(tmp_path).env
    first, second = folds = _two_years(env)
    _passes(env, _ns([first, second, folds]))
    # The fold locks are the union over all stages, so the lock-set stage alone suffices.
    _passes(env, _ns([folds]))


# A calendar from 2003, so a plan may test 2004, 2005 and 2006 (a 2004 fold needs 2003 to train).
DAYS_2003 = [
    (date(2003, 1, 1) + timedelta(days=n)).isoformat()
    for n in range(5 * 366)
    if (date(2003, 1, 1) + timedelta(days=n)).weekday() < 5
]
THREE_YEARS = {"start": "2003-01-01", "end": "2006-12-31", "test_years": [2004, 2005, 2006]}


def _three_folds(env):
    _enable_synthetic(env, walk_forward=THREE_YEARS)
    return sorted(_lock(env, _fold(year=year, days=DAYS_2003)) for year in (2004, 2005, 2006))


def test_a_lock_set_missing_a_plan_year_is_refused(tmp_path):
    env = _world(tmp_path).env
    folds = _three_folds(env)
    _passes(env, _ns([*folds, folds]))
    # Every plan year has its fold lock (the single-lock stages), but the set omits one.
    reason = _reason(env, _ns([*folds, folds[:2]]))
    assert reason == "fold_set_incomplete"


def test_a_second_stage_with_the_full_set_is_refused(tmp_path):
    env = _world(tmp_path).env
    folds = _two_years(env)
    assert _reason(env, _ns([folds, list(folds)])) == "fold_set_duplicated"


def test_a_lock_set_metric_off_the_test_partition_is_refused(tmp_path):
    env = _world(tmp_path).env
    folds = _two_years(env)
    assert _reason(env, _ns([folds], partition="train")) == "fold_set_partition"


def test_two_single_lock_stages_may_share_a_fold_lock(tmp_path):
    env = _world(tmp_path).env
    first, second = folds = _two_years(env)
    _passes(env, _ns([first, first, second, folds]))


def test_a_lock_set_alone_still_needs_every_plan_year(tmp_path):
    env = _world(tmp_path).env
    _enable_synthetic(env, walk_forward=THREE_YEARS)
    folds = sorted(_lock(env, _fold(year=year, days=DAYS_2003)) for year in (2005, 2006))
    assert _reason(env, _ns([folds])) == "fold_year_missing"


def test_fold_years_reads_the_stored_locks(tmp_path):
    from tessera_control.research_split_checks import fold_years

    env = _world(tmp_path).env
    folds = _two_years(env)
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        assert fold_years(connection, folds) == frozenset({2005, 2006})
        with pytest.raises(RequiredCheckRefused) as refused:
            fold_years(connection, [*folds, "split_lock_nope"])
    finally:
        connection.close()
    assert str(refused.value).split(": ")[2] == "split_lock_missing"


def test_a_fold_that_tests_a_year_the_plan_does_not_name_is_refused(tmp_path):
    env = _world(tmp_path).env
    _enable_synthetic(env)
    other = _lock(env, _fold(year=2006))
    assert _reason(env, _ns([other])) == "fold_not_in_plan"


def test_sessions_outside_the_plans_range_are_refused(tmp_path):
    """Review F-M1(c): the lock's calendar is checked against the plan."""
    env = _world(tmp_path).env
    narrow = {"walk_forward": {"start": "2004-06-01", "end": "2006-12-31", "test_years": [2005]}}
    _enable_synthetic(env, **narrow)
    assert _reason(env, _ns([_lock(env, _fold())])) == "calendar_outside_plan"


def test_two_folds_on_different_calendars_are_refused(tmp_path):
    env = _world(tmp_path).env
    _enable_synthetic(env, walk_forward={**PLAN["walk_forward"], "test_years": [2005, 2006]})
    first = _fold(year=2005)
    # The same fold with one mid-range session missing from every partition: embargo,
    # train and the rebuild no longer see it, so build it on a calendar that lacks the day.
    gone = "2004-07-01"
    calendar = [d for d in DAYS if d != gone]
    built = purged_walk_forward(
        calendar,
        test_start="2006-01-01",
        test_end="2006-12-31",
        embargo_sessions=3,
        label_horizon=1,
    )
    second = {name: list(part.keys) for name, part in built.partitions().items()}
    used = {key for name, keys in second.items() if name != "policy" for key in keys}
    second["holdout"] = [d for d in DAYS if "2007-01-01" <= d <= "2007-12-31" and d not in used]
    reason = _reason(env, _ns([_lock(env, first), _lock(env, second)]))
    assert reason == "calendar_inconsistent"


def test_a_fold_that_tests_part_of_its_year_is_refused(tmp_path):
    """Review R-5: a fold's test partition covers every union-calendar session of its year."""
    env = _world(tmp_path).env
    _enable_synthetic(env, walk_forward={**PLAN["walk_forward"], "test_years": [2005, 2006]})
    built = purged_walk_forward(
        DAYS,
        test_start="2005-01-01",
        test_end="2005-06-30",
        embargo_sessions=3,
        label_horizon=1,
    )
    half = {name: list(part.keys) for name, part in built.partitions().items()}
    half["holdout"] = _fold()["holdout"]
    reason = _reason(env, _ns([_lock(env, half), _lock(env, _fold(year=2006))]))
    assert reason == "fold_year_incomplete"


def test_locks_with_different_sealed_holdouts_are_refused(tmp_path):
    """Review R-9: every lock carries the same sealed holdout."""
    env = _world(tmp_path).env
    _enable_synthetic(env, walk_forward={**PLAN["walk_forward"], "test_years": [2005, 2006]})
    first, second = _fold(year=2005), _fold(year=2006)
    second["holdout"] = [d for d in second["holdout"] if d <= "2007-06-30"]
    reason = _reason(env, _ns([_lock(env, first), _lock(env, second)]))
    assert reason == "holdout_inconsistent"


def test_a_synthetic_campaign_meeting_every_required_check_is_admitted(tmp_path, monkeypatch):
    """End to end: module pin, as-of, locked plan with kill conditions, a gate whose criteria
    are measured, and a purged walk-forward split lock: the campaign is admitted."""
    env = _world(tmp_path).env
    recorded, config_digest, (plan, plan_digest) = _enable_synthetic(env)
    criteria = [
        {"metric": "lift_vs_baseline", "comparison": "gt", "threshold": 0, "stage_key": "score"},
        {"metric": "lift_vs_null", "comparison": "gt", "threshold": 0},
    ]
    gate, gate_digest = _locked(env, "gate", {"criteria": criteria})
    lock = _lock(env, _fold())
    monkeypatch.setattr(
        availability, "snapshot_available_at", lambda connection, sid: "2004-06-01T00:00:00Z"
    )
    names = ("lift_vs_baseline", "lift_vs_null")
    stage = _stage(
        env,
        key="score",
        metrics=[{"name": n, "path": "data.json", "json_pointer": f"/{n}"} for n in names],
        gate_evidence={
            "split_lock_id": lock,
            "seed": 7,
            "metrics": [{"name": n, "partition": "test", "unit": "ratio"} for n in names],
        },
    )
    spec = _spec(env, stage) | {
        "module_id": "tessera.synthetic",
        "module_digest": recorded.digest,
        "config_digest": config_digest,
        "as_of": "2004-12-31T00:00:00Z",
        "experiments": [
            {"experiment_id": plan, "content_digest": plan_digest, "role": "plan"},
            {
                "experiment_id": gate,
                "content_digest": gate_digest,
                "role": "gate",
                "stage_keys": ["score"],
            },
        ],
    }
    submitted = env.submit(spec=spec)
    assert submitted["status"] == "submitted"
    # The same campaign with a short-embargo lock is refused by this check alone.
    short = json.loads(json.dumps(spec))
    short["stages"][0]["gate_evidence"]["split_lock_id"] = _lock(env, _fold(embargo=2))
    with pytest.raises(RequiredCheckRefused) as refused:
        env.submit(spec=short)
    assert (refused.value.code, refused.value.check) == (
        REQUIRED_CHECK_FAILED,
        "purged_walk_forward",
    )


# -- gate v2: the plan's sealed-holdout claim scope -------------------------------------------

_PIN = {"snapshot_id": "snap_example", "digest": "a" * 64}


def _declared(env):
    from tessera_control.research_split_checks import declared_split_policy

    connection = _connect(env.state / "tessera.sqlite3")
    try:
        return declared_split_policy(connection, "tessera.synthetic")
    finally:
        connection.close()


def test_the_declared_policy_carries_the_claim_scope(tmp_path):
    (tmp_path / "plain").mkdir()
    env = _world(tmp_path / "plain").env
    _enable_synthetic(env)
    declared = _declared(env)
    assert declared["holdout_claim_scope"] is None
    assert declared["holdout_snapshot"] is None

    reset_modules()
    reset_metric_categories()
    (tmp_path / "scoped").mkdir()
    env = _world(tmp_path / "scoped").env
    holdout = {**PLAN["sealed_holdout"], "snapshot": _PIN, "claim_scope": "example/holdout"}
    _enable_synthetic(env, sealed_holdout=holdout)
    declared = _declared(env)
    assert declared["holdout_claim_scope"] == "example/holdout"
    assert declared["holdout_snapshot"] == ("snap_example", "a" * 64)


@pytest.mark.parametrize("bad", ["", "Example", "-x", "a" * 129, 7, ["example"], {"x": 1}])
def test_a_malformed_claim_scope_fails_closed(tmp_path, monkeypatch, bad):
    env = _world(tmp_path).env
    _enable_synthetic(env)
    module = synthetic()
    real = module.split_policy

    def forged(config, *, resolve):
        policy = real(config, resolve=resolve)
        return {**policy, "holdout": {**policy["holdout"], "claim_scope": bad}}

    monkeypatch.setattr(module, "split_policy", forged)
    with pytest.raises(RequiredCheckRefused) as refused:
        _declared(env)
    assert "split_policy_unavailable" in str(refused.value)
    assert "claim scope" in str(refused.value)
