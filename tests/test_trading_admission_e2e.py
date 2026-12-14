"""A campaign that pins the real Trading module can be admitted (review F-m8).

Every required check was unit-tested on its own; this puts them together with the real
``tessera_trading`` module: module pin and config digest, the locked Trading plan, strict as-of
admission, a gate whose criteria are measured against a baseline and a null, and one purged
walk-forward split lock per plan test year with a sealed holdout. Synthetic data only.
"""

from __future__ import annotations

import json

import pytest
from test_campaign_code_receipts import _spec, _stage
from test_research_experiments import content as plan_content
from test_research_split_checks import NOW, PLAN, _fold, _lock, _locked, _world
from trading_package import install_trading, trading, trading_plan_content

from tessera_control import availability
from tessera_control.evaluation_models import reset_metric_categories
from tessera_control.research_checks import REQUIRED_CHECK_FAILED, RequiredCheckRefused
from tessera_control.research_experiments import validate_experiment_content
from tessera_control.research_module_state import validate_module_config
from tessera_control.research_modules import (
    register_module,
    reset_modules,
    stamp_registered_config,
)

NAMES = ("lift_vs_baseline", "lift_vs_null")


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    reset_modules()
    reset_metric_categories()
    install_trading(monkeypatch)
    yield
    reset_modules()
    reset_metric_categories()


def _plan_extension(**scoring):
    example = trading().example_experiment()
    return trading_plan_content(
        walk_forward={**example["walk_forward"], **PLAN["walk_forward"]},
        sealed_holdout={**example["sealed_holdout"], **PLAN["sealed_holdout"]},
        scoring={**example["scoring"], **scoring},
    )


def _enable_trading(env, **scoring):
    module = trading()
    recorded = register_module(module)
    kill = [{"metric": "trading.net_sharpe", "comparison": "le", "threshold": 0}]
    content, _ = validate_experiment_content(
        plan_content(
            dates={"start": "2004-01-01", "end": "2006-12-31", "test_dates": ["2005-01-03"]},
            extensions={"trading": _plan_extension(**scoring)},
            kill_conditions=kill,
            metric_categories=["calibration", "trading.net_sharpe"],
        )
    )
    plan, plan_digest = _locked(env, "plan", content)
    config = {"experiment_ref": f"{plan}@{plan_digest}"}
    _, config_digest = validate_module_config(module.config_model(), config)
    stamp_registered_config("tessera.trading", config_digest)
    env.execute(
        """INSERT INTO research_module_state (module_id, enabled, module_version, module_digest,
        config_json, config_digest, revision, updated_at, updated_by)
        VALUES ('tessera.trading', 1, ?, ?, ?, ?, 1, ?, 'test')""",
        recorded.manifest.module_version,
        recorded.digest,
        json.dumps(config),
        config_digest,
        NOW,
    )
    return recorded, config_digest, (plan, plan_digest)


def _campaign(env, recorded, config_digest, plan, lock_ids):
    criteria = [
        {"metric": "lift_vs_baseline", "comparison": "gt", "threshold": 0, "stage_key": "score"},
        {"metric": "lift_vs_null", "comparison": "gt", "threshold": 0},
    ]
    gate, gate_digest = _locked(env, "gate", {"criteria": criteria})
    stages = [
        _stage(
            env,
            key="score" if index == 0 else f"score{index}",
            metrics=[{"name": n, "path": "data.json", "json_pointer": f"/{n}"} for n in NAMES],
            gate_evidence={
                "split_lock_id": lock,
                "seed": 7,
                "metrics": [{"name": n, "partition": "test", "unit": "ratio"} for n in NAMES],
            },
        )
        for index, lock in enumerate(lock_ids)
    ]
    return _spec(env, *stages) | {
        "module_id": "tessera.trading",
        "module_digest": recorded.digest,
        "config_digest": config_digest,
        "as_of": "2004-12-31T00:00:00Z",
        "experiments": [
            {"experiment_id": plan[0], "content_digest": plan[1], "role": "plan"},
            {
                "experiment_id": gate,
                "content_digest": gate_digest,
                "role": "gate",
                "stage_keys": ["score"],
            },
        ],
    }


def test_a_trading_campaign_meeting_every_required_check_is_admitted(tmp_path, monkeypatch):
    env = _world(tmp_path).env
    recorded, config_digest, plan = _enable_trading(env)
    monkeypatch.setattr(
        availability, "snapshot_available_at", lambda connection, sid: "2004-06-01T00:00:00Z"
    )
    spec = _campaign(env, recorded, config_digest, plan, [_lock(env, _fold())])
    assert env.submit(spec=spec)["status"] == "submitted"


def test_each_required_check_still_refuses_what_it_should_for_trading(tmp_path, monkeypatch):
    env = _world(tmp_path).env
    recorded, config_digest, plan = _enable_trading(env)
    monkeypatch.setattr(
        availability, "snapshot_available_at", lambda connection, sid: "2004-06-01T00:00:00Z"
    )
    for lock_partitions in (_fold(embargo=2), _fold(holdout=False)):
        spec = _campaign(env, recorded, config_digest, plan, [_lock(env, lock_partitions)])
        with pytest.raises(RequiredCheckRefused) as refused:
            env.submit(spec=spec)
        assert (refused.value.code, refused.value.check) == (
            REQUIRED_CHECK_FAILED,
            "purged_walk_forward",
        )


def test_an_unscored_trading_campaign_without_a_gate_stage_is_admitted(tmp_path, monkeypatch):
    """Under a locked plan marking ``scoring.unscored``, a strict campaign with one non-gate
    stage that binds only the plan passes all four Trading checks; the gate campaign that an
    ordinary plan admits is refused."""
    env = _world(tmp_path).env
    recorded, config_digest, plan = _enable_trading(env, unscored=True)
    monkeypatch.setattr(
        availability, "snapshot_available_at", lambda connection, sid: "2004-06-01T00:00:00Z"
    )
    summary = {"name": "summary", "path": "summary.json", "kind": "other", "max_bytes": 1024}
    spec = _spec(env, _stage(env, key="summary", outputs=[summary])) | {
        "module_id": "tessera.trading",
        "module_digest": recorded.digest,
        "config_digest": config_digest,
        "as_of": "2004-12-31T00:00:00Z",
        "experiments": [{"experiment_id": plan[0], "content_digest": plan[1], "role": "plan"}],
    }
    assert env.submit(spec=spec)["status"] == "submitted"
    gated = _campaign(env, recorded, config_digest, plan, [_lock(env, _fold())])
    with pytest.raises(RequiredCheckRefused) as refused:
        env.submit(spec=gated)
    assert refused.value.code == "score_plan_unscored"
