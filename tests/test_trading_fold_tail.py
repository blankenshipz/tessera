"""The trading plan's optional test-input tail helper (fold-cut honesty)."""

from __future__ import annotations

import pytest
from tessera_trading.fold_tail import (
    MAX_TAIL_DAYS,
    TestInputTail,
    check_tail_matches_plan,
    parse_test_input_tail,
    split_policy_entries,
)

from tessera_control.fold_input_tail import TAIL_KEY, policy_tail_days
from tessera_control.split_policy import purged_walk_forward


def test_unset_tail_omits_the_key():
    assert parse_test_input_tail(None) is None
    assert split_policy_entries(None) == {}
    check_tail_matches_plan(None, label_horizon_sessions=5)


def test_set_tail_emits_core_key_in_the_form_core_parses():
    tail = parse_test_input_tail({"days": 35, "horizon_sessions": 5})
    assert tail == TestInputTail(days=35, horizon_sessions=5)
    entries = split_policy_entries(tail)
    assert entries == {TAIL_KEY: "35"}
    assert policy_tail_days(entries) == 35
    check_tail_matches_plan(tail, label_horizon_sessions=5)


def test_entries_match_the_core_policy_record_key():
    fold = purged_walk_forward(
        [f"2000-01-{day:02d}" for day in range(3, 29)],
        test_start="2000-01-20",
        test_end="2000-01-21",
        embargo_sessions=2,
        label_horizon=1,
        test_input_tail_days=10,
    )
    assert set(split_policy_entries(TestInputTail(10, 1))) <= set(fold.policy_record())


@pytest.mark.parametrize(
    "value",
    [
        {"days": -1, "horizon_sessions": 5},
        {"days": 0, "horizon_sessions": 5},
        {"days": 1.5, "horizon_sessions": 5},
        {"days": "30", "horizon_sessions": 5},
        {"days": True, "horizon_sessions": 5},
        {"days": MAX_TAIL_DAYS + 1, "horizon_sessions": 5},
        {"days": 30},
        {"days": 30, "horizon_sessions": 0},
        {"days": 30, "horizon_sessions": -2},
        {"days": 30, "horizon_sessions": 5, "extra": 1},
        [30, 5],
        30,
    ],
)
def test_invalid_tail_is_refused(value):
    with pytest.raises(ValueError):
        parse_test_input_tail(value)


def test_maximum_tail_is_accepted():
    assert parse_test_input_tail({"days": MAX_TAIL_DAYS, "horizon_sessions": 1}).days == 120


def test_horizon_must_match_the_plan_label_horizon():
    with pytest.raises(ValueError, match="label_horizon_sessions"):
        check_tail_matches_plan(TestInputTail(30, 3), label_horizon_sessions=5)


# ---- module wiring: the experiment field and the split_policy hook ----

_CONFIG = {"experiment_ref": "rexp_" + "a" * 32 + "@" + "b" * 64}


def _module():
    from trading_package import trading

    return trading()


def _plan(**changes):
    from trading_package import trading_plan_content

    return trading_plan_content(**changes)


def _policy(plan):
    return _module().split_policy(_CONFIG, resolve=lambda *_args: dict(plan))


def _tail(plan, days=35):
    return {"days": days, "horizon_sessions": plan["label_horizon_sessions"]}


def test_module_emits_the_tail_key_only_when_the_plan_declares_it():
    plan = _plan()
    assert "test_input_tail" not in plan
    assert TAIL_KEY not in _policy(plan)
    declared = _policy(_plan(test_input_tail=_tail(plan)))
    assert declared[TAIL_KEY] == "35"
    assert policy_tail_days(declared) == 35
    assert {k: v for k, v in declared.items() if k != TAIL_KEY} == _policy(plan)


def test_a_plan_without_a_tail_keeps_its_dump_and_digest():
    import hashlib
    import json

    module = _module()
    plan = _plan()
    dumped = module.validate_experiment(plan)
    assert "test_input_tail" not in dumped
    explicit_none = module.validate_experiment(plan | {"test_input_tail": None})
    assert explicit_none == dumped

    def digest(value):
        return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()

    assert digest(explicit_none) == digest(dumped)
    assert module.validate_experiment(_plan(test_input_tail=_tail(plan)))["test_input_tail"] == (
        _tail(plan)
    )


@pytest.mark.parametrize(
    "tail",
    [
        {"days": 0},
        {"days": MAX_TAIL_DAYS + 1},
        {"days": "30"},
        {"days": True},
        {"days": 1.5},
        {"extra": 1},
    ],
)
def test_module_refuses_an_invalid_tail(tail):
    from pydantic import ValidationError

    plan = _plan()
    with pytest.raises(ValidationError):
        _module().validate_experiment(plan | {"test_input_tail": _tail(plan) | tail})
    with pytest.raises(ValidationError):
        _module().validate_experiment(plan | {"test_input_tail": {"days": 30}})


def test_module_refuses_a_tail_horizon_other_than_the_label_horizon():
    from pydantic import ValidationError

    plan = _plan()
    wrong = {"days": 30, "horizon_sessions": plan["label_horizon_sessions"] + 1}
    with pytest.raises(ValidationError, match="label_horizon_sessions"):
        _module().validate_experiment(plan | {"test_input_tail": wrong})
    with pytest.raises(Exception, match="label_horizon_sessions"):
        _policy(plan | {"test_input_tail": wrong})


def test_the_reported_tail_builds_a_lock_core_reads_back():
    plan = _plan()
    policy = _policy(_plan(test_input_tail=_tail(plan, days=40)))
    fold = purged_walk_forward(
        [f"2000-{month:02d}-{day:02d}" for month in (10, 11, 12) for day in range(1, 29)],
        test_start="2000-12-01",
        test_end="2000-12-15",
        embargo_sessions=policy["embargo_sessions"],
        label_horizon=policy["label_horizon_sessions"],
        test_input_tail_days=int(policy[TAIL_KEY]),
    )
    # Core reads the tail from the lock's policy partition, written as ``name=value`` keys.
    record = dict(key.partition("=")[::2] for key in fold.partitions()["policy"].keys)
    assert record[TAIL_KEY] == policy[TAIL_KEY]
    assert policy_tail_days(record) == 40


@pytest.fixture
def real_trading(monkeypatch):
    from trading_package import install_trading

    from tessera_control.evaluation_models import reset_metric_categories
    from tessera_control.research_modules import reset_modules

    reset_modules()
    reset_metric_categories()
    install_trading(monkeypatch)
    yield
    reset_modules()
    reset_metric_categories()


@pytest.mark.parametrize("days", [None, 40])
def test_core_reads_the_tail_from_the_real_hook_and_a_locked_plan(
    real_trading, tmp_path, monkeypatch, days
):
    """Unmocked: the registered Trading module, an enabled row and a locked plan. Pins the
    string form the hook emits, which core's reader requires."""
    import sqlite3
    from types import SimpleNamespace

    import test_trading_admission_e2e as e2e
    from campaign_fixture import _connect

    from tessera_control.availability import _plan_declared_tail

    base = e2e._plan_extension
    horizon = base()["label_horizon_sessions"]
    if days is not None:
        tail = {"days": days, "horizon_sessions": horizon}
        monkeypatch.setattr(e2e, "_plan_extension", lambda: base() | {"test_input_tail": tail})
    env = e2e._world(tmp_path).env
    e2e._enable_trading(env)
    connection = _connect(env.state / "tessera.sqlite3")
    connection.row_factory = sqlite3.Row
    got = _plan_declared_tail(connection, SimpleNamespace(module_id="tessera.trading"))
    assert got == (None if days is None else (days, horizon))
