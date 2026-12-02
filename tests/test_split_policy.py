"""Day-keyed purged walk-forward SplitPolicy (ADR 0192)."""

from __future__ import annotations

import pytest

from tessera_control.gate_evidence_models import CreateSplitLock
from tessera_control.split_policy import purged_walk_forward


def _days(start: int, end: int) -> list[str]:
    return [f"2020-01-{day:02d}" for day in range(start, end + 1)]


def test_purge_and_embargo_are_excluded_from_train_and_test():
    # Calendar 1..20 January. Test = 11..15. Embargo 2 sessions; label horizon 3.
    fold = purged_walk_forward(
        _days(1, 20),
        test_start="2020-01-11",
        test_end="2020-01-15",
        embargo_sessions=2,
        label_horizon=3,
    )
    assert fold.test == tuple(_days(11, 15))
    # Embargo at the boundary: 01-09, 01-10; after the test: 01-16, 01-17.
    assert fold.embargo == ("2020-01-09", "2020-01-10", "2020-01-16", "2020-01-17")
    # 01-08's next 3 sessions include 01-11 (test) so it is purged.
    # 01-07's next 3 sessions are 01-08..01-10, which are not test.
    assert fold.purged == ("2020-01-08",)
    assert fold.train == tuple(_days(1, 7))
    assert set(fold.train).isdisjoint(fold.test)
    assert set(fold.embargo).isdisjoint(set(fold.train) | set(fold.test))
    assert set(fold.purged).isdisjoint(set(fold.train) | set(fold.test))
    lock = CreateSplitLock(name="fold-example", partitions=fold.partitions())
    # M-11: the excluded sets and the policy are locked too, so the digest proves them.
    assert set(lock.partitions) == {"train", "test", "embargo", "purged", "policy"}
    assert lock.partitions["train"].keys == list(fold.train)
    assert lock.partitions["embargo"].keys == list(fold.embargo)
    assert lock.partitions["purged"].keys == list(fold.purged)


def test_day_keys_and_the_member_cap_are_enforced(monkeypatch):
    with pytest.raises(ValueError, match=r"\(day, entity\)"):
        purged_walk_forward(
            ["2020-01-02|AAPL"],
            test_start="2020-01-02",
            test_end="2020-01-02",
            embargo_sessions=0,
            label_horizon=0,
        )
    with pytest.raises(ValueError, match="unique"):
        purged_walk_forward(
            ["2020-01-01", "2020-01-01", "2020-01-02"],
            test_start="2020-01-02",
            test_end="2020-01-02",
            embargo_sessions=0,
            label_horizon=0,
        )
    import tessera_control.split_policy as policy

    monkeypatch.setattr(policy, "MAX_SPLIT_MEMBERS", 3)
    with pytest.raises(ValueError, match="member limit"):
        policy.purged_walk_forward(
            _days(1, 5),
            test_start="2020-01-04",
            test_end="2020-01-05",
            embargo_sessions=0,
            label_horizon=0,
        )


def test_empty_train_or_test_is_refused():
    with pytest.raises(ValueError, match="no calendar days"):
        purged_walk_forward(
            _days(1, 5),
            test_start="2020-02-01",
            test_end="2020-02-02",
            embargo_sessions=0,
            label_horizon=0,
        )
    # All pre-test days purged or embargoed.
    with pytest.raises(ValueError, match="no training days"):
        purged_walk_forward(
            _days(1, 5),
            test_start="2020-01-02",
            test_end="2020-01-05",
            embargo_sessions=1,
            label_horizon=0,
        )


def test_existing_create_split_lock_payload_is_unchanged():
    """The current lock model is untouched: a hand-built bag of keys still validates."""
    lock = CreateSplitLock(
        name="classic-holdout",
        partitions={
            "train": {"keys": ["a", "b"]},
            "holdout": {"keys": ["c"]},
        },
    )
    dumped = lock.model_dump(mode="json")
    assert "policy" not in dumped
    assert "embargo" not in dumped
    assert set(dumped["partitions"]) == {"train", "holdout"}
    assert dumped["partitions"]["holdout"]["keys"] == ["c"]


# -- M-11: the lock records and proves how it was built ------------------------------------


def _fold(**over):
    args = {
        "test_start": "2020-01-11",
        "test_end": "2020-01-15",
        "embargo_sessions": 2,
        "label_horizon": 3,
    } | over
    return purged_walk_forward(_days(1, 20), **args)


def test_policy_partition_records_the_parameters_and_verifies():
    from tessera_control.split_policy import verify_policy_partitions

    fold = _fold()
    record = fold.policy_record()
    assert record == {
        "kind": "purged_walk_forward",
        "key": "day",
        "test_start": "2020-01-11",
        "test_end": "2020-01-15",
        "embargo_sessions": 2,
        "label_horizon": 3,
    }
    lock = CreateSplitLock(name="fold", partitions=fold.partitions())
    dumped = lock.model_dump(mode="json")["partitions"]
    assert "embargo_sessions=2" in dumped["policy"]["keys"]
    assert verify_policy_partitions(dumped, _days(1, 20)) == fold


def test_a_hand_made_or_altered_lock_fails_verification():
    from tessera_control.split_policy import verify_policy_partitions

    with pytest.raises(ValueError, match="not built by a split policy"):
        verify_policy_partitions({"train": {"keys": ["2020-01-01"]}}, _days(1, 20))
    parts = {k: list(v.keys) for k, v in _fold().partitions().items()}
    leaky = dict(parts, train=[*parts["train"], "2020-01-08"])  # a purged day put back
    with pytest.raises(ValueError, match="differs"):
        verify_policy_partitions(leaky, _days(1, 20))
    no_embargo = {k: v for k, v in parts.items() if k != "embargo"}
    with pytest.raises(ValueError, match="differs"):
        verify_policy_partitions(no_embargo, _days(1, 20))


def test_timestamp_keys_are_accepted_and_mixed_kinds_refused():
    episodes = [f"2026-03-01T{hour:02d}:00:00Z" for hour in range(12)]
    fold = purged_walk_forward(
        episodes,
        test_start="2026-03-01T08:00:00Z",
        test_end="2026-03-01T11:00:00Z",
        embargo_sessions=1,
        label_horizon=1,
    )
    assert fold.key_kind == "timestamp"
    assert fold.test[0] == "2026-03-01T08:00:00Z"
    with pytest.raises(ValueError, match="same kind"):
        purged_walk_forward(
            [*episodes, "2026-03-02"],
            test_start="2026-03-01T08:00:00Z",
            test_end="2026-03-01T11:00:00Z",
            embargo_sessions=0,
            label_horizon=0,
        )


def test_synthetic_split_policy_feeds_the_base_split_kind():
    from synthetic_module_fixture import synthetic, synthetic_plan_content

    config = {"experiment_ref": "rexp_" + "0" * 32 + "@" + "0" * 64}
    policy = synthetic().split_policy(config, resolve=lambda *_: synthetic_plan_content())
    assert policy["kind"] == "purged_walk_forward"
    fold = purged_walk_forward(
        [f"2001-01-{day:02d}" for day in range(1, 31)],
        test_start="2001-01-21",
        test_end="2001-01-30",
        embargo_sessions=policy["embargo_sessions"],
        label_horizon=policy["label_horizon_sessions"],
    )
    assert len(fold.embargo) == policy["embargo_sessions"]
    # The EXAMPLE card's embargo is at least its label horizon, so nothing is purged.
    assert fold.purged == ()


def test_a_walk_forward_lock_without_a_sealed_holdout_is_refused_by_default():
    from tessera_control.split_policy import walk_forward_lock_problem

    days = [f"2020-01-{d:02d}" for d in range(1, 29)]
    fold = purged_walk_forward(
        days, test_start="2020-01-20", test_end="2020-01-28", embargo_sessions=2, label_horizon=1
    )
    parts = {name: part.keys for name, part in fold.partitions().items()}
    assert "holdout" not in parts
    problem = walk_forward_lock_problem(
        parts, required_embargo_sessions=2, required_label_horizon=1
    )
    assert problem is not None and problem[0] == "holdout_missing"
    # Only a caller that says so may do without one.
    assert (
        walk_forward_lock_problem(
            parts, required_embargo_sessions=2, required_label_horizon=1, require_holdout=False
        )
        is None
    )
