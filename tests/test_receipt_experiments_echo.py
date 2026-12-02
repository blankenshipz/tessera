"""Campaign receipts echo bound experiments; unbound receipts keep their bytes (platform
patch 2, ADR 0194). Synthetic fixtures only."""

from __future__ import annotations

import json

import pytest
from campaign_runner_harness import World, dump
from test_campaign_code_receipts import _grants_to, _receipt, _spec, _stage
from test_research_experiment_binding import _binding, _experiment

from tessera_control import campaign_receipts
from tessera_control.store import _connect, canonical_digest


@pytest.fixture
def world(tmp_path):
    world = World(tmp_path)
    _grants_to(world)
    return world


def _stored(world, campaign_id):
    row = world.row(
        "SELECT receipt_json, receipt_digest FROM campaign_receipts WHERE campaign_id=?",
        campaign_id,
    )
    return row["receipt_json"], row["receipt_digest"]


def _rebuilt(world, campaign_id, monkeypatch, *, without_echo):
    """Rebuild the terminal receipt now, optionally as the code before this patch built it."""
    with monkeypatch.context() as patch:
        if without_echo:
            patch.setattr(campaign_receipts, "receipt_experiments_section", lambda c, s: {})
        connection = _connect(world.env.state / "tessera.sqlite3")
        try:
            campaign = connection.execute(
                "SELECT * FROM campaigns WHERE id=?", (campaign_id,)
            ).fetchone()
            return campaign_receipts.build_receipt(connection, campaign, campaign["status"])
        finally:
            connection.close()


def test_an_unbound_campaign_receipt_is_byte_identical_to_before(world, monkeypatch):
    env = world.env
    campaign = world.campaign(_spec(env, _stage(env)))
    world.tick_all(campaign["id"])
    assert world.status(campaign["id"]) == "succeeded", dump(world, campaign["id"])
    body, digest = _stored(world, campaign["id"])
    assert "experiments" not in json.loads(body)
    before, before_digest = _rebuilt(world, campaign["id"], monkeypatch, without_echo=True)
    after, after_digest = _rebuilt(world, campaign["id"], monkeypatch, without_echo=False)
    assert after == before and after_digest == before_digest
    assert canonical_digest(json.loads(body)) == digest == after_digest


def test_a_bound_campaign_receipt_echoes_each_binding(world, monkeypatch):
    env = world.env
    plan, (_, plan_digest) = _experiment(env, "plan", statuses=("locked", "locked"))
    gate, (gate_digest,) = _experiment(env, "gate")
    stage = _stage(env)
    spec = _spec(env, stage) | {
        "experiments": [
            _binding(plan, plan_digest),
            _binding(gate, gate_digest, role="gate"),
        ]
    }
    campaign = world.campaign(spec)
    world.tick_all(campaign["id"])
    assert world.status(campaign["id"]) == "succeeded", dump(world, campaign["id"])
    receipt = _receipt(world, campaign["id"])
    assert receipt["experiments"] == [
        {"experiment_id": plan, "content_digest": plan_digest, "version": 2, "role": "plan"},
        {"experiment_id": gate, "content_digest": gate_digest, "version": 1, "role": "gate"},
    ]
    # The echo is the only difference from the pre-patch receipt, and it is digest-covered.
    body, digest = _stored(world, campaign["id"])
    before, before_digest = _rebuilt(world, campaign["id"], monkeypatch, without_echo=True)
    assert {k: v for k, v in json.loads(body).items() if k != "experiments"} == before
    assert before_digest != digest == canonical_digest(json.loads(body))


def test_the_section_is_omitted_for_absent_or_empty_bindings():
    section = campaign_receipts.receipt_experiments_section
    assert section(None, json.dumps({"stages": []})) == {}
    assert section(None, json.dumps({"experiments": []})) == {}
    assert section(None, "not json") == {}
