"""Campaign preflight (ADR 0276) read scope and derivation edge cases.

- Audit O-05: an agent reading its own campaign's preflight never learns the id of a preflight
  campaign someone else ran; it still sees that the preflight passed (what admission checks).
- ADR 0278: a stage's checkpoint interval is dropped from the derived preflight stage, so a
  spec with a typical interval can still be preflighted.
"""

from __future__ import annotations

import pytest
from campaign_fixture import Env
from test_campaign_preflight import (
    DATA,
    _finish,
    _parse,
    _pipeline,
    _real_spec,
    _spec,
    _stage,
)

from tessera_control import campaign_providers as cp
from tessera_control.campaign_preflight import derive_preflight
from tessera_control.campaign_provider_worker import register_from_config
from tessera_control.campaign_store import CampaignStore

ACTIONS = ["campaign:submit", "campaign:read"]


@pytest.fixture(autouse=True)
def _restore_local_docker():
    yield
    register_from_config(None)


def test_an_agent_sees_passed_but_not_another_principals_preflight_id(tmp_path):
    env = Env(tmp_path)
    cp.configure_providers({"local_docker": {"worker_principal_id": env.worker["id"]}})
    agent = env.agent(ACTIONS, "alice")
    spec = _real_spec(env)
    mine = env.submit(agent, spec=spec)
    store = CampaignStore(env.state)

    # The owner runs the preflight of the same spec; it succeeds.
    derived = store.get_campaign_preflight(env.owner, mine["id"])["spec"]
    foreign = env.submit(spec=derived)
    _finish(env, foreign["id"])

    seen = store.get_campaign_preflight(agent, mine["id"])
    assert seen["passed"] is True
    assert seen["passed_by"] is None
    assert foreign["id"] not in repr(seen)

    # A person reads every campaign, so the owner still sees which one passed.
    owner_view = store.get_campaign_preflight(env.owner, mine["id"])
    assert owner_view["passed"] is True and owner_view["passed_by"] == foreign["id"]


def test_an_agent_sees_its_own_preflight_id(tmp_path):
    env = Env(tmp_path)
    cp.configure_providers({"local_docker": {"worker_principal_id": env.worker["id"]}})
    agent = env.agent(ACTIONS, "alice")
    mine = env.submit(agent, spec=_real_spec(env))
    store = CampaignStore(env.state)
    own = env.submit(agent, spec=store.get_campaign_preflight(agent, mine["id"])["spec"])
    assert store.get_campaign_preflight(agent, mine["id"])["passed"] is False
    _finish(env, own["id"])
    seen = store.get_campaign_preflight(agent, mine["id"])
    assert seen["passed"] is True and seen["passed_by"] == own["id"]


def _checkpointed(key, every):
    stage = _stage(key, [DATA], argv=("python", "-m", "train"), max_duration_seconds=2400)
    stage["outputs"] = [
        {"name": "result", "path": "result.json", "kind": "other", "max_bytes": 1024},
        {"name": "checkpoint", "path": "checkpoint.bin", "kind": "other", "max_bytes": 1024},
        {
            "name": "diagnostic",
            "path": "runtime-diagnostic.log",
            "kind": "other",
            "max_bytes": 1024,
        },
    ]
    stage["checkpoint_every_seconds"] = every
    return stage


@pytest.mark.parametrize("every", [300, 600])
def test_a_checkpoint_interval_is_dropped_from_the_derived_stage(every):
    spec = _parse(_spec(_checkpointed("train", every), preflight={}))
    assert spec.stages[0].checkpoint_every_seconds == every
    derived = derive_preflight(spec)
    stage = derived.spec.stages[0]
    assert stage.max_duration_seconds == 120
    assert stage.checkpoint_every_seconds is None
    assert "checkpoint_every_seconds" not in derived.spec.model_dump(mode="json")["stages"][0]


def test_a_spec_without_a_checkpoint_interval_derives_as_before():
    derived = derive_preflight(_parse(_pipeline(preflight={})))
    assert all(stage.checkpoint_every_seconds is None for stage in derived.spec.stages)
