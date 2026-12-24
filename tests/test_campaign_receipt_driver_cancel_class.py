"""The campaign receipt's ``driver_cancel_class``: the live-check driver's closed cancel cause
class read from the stored live receipt, reporting only."""

from __future__ import annotations

import json

import pytest
from salad_campaign_fixture import SaladWorld, salad_provider_reset, salad_stage  # noqa: F401
from test_campaign_salad_settlement import CLEAN, run

from tessera_control.salad_live_check import CANCEL_CAUSE_CLASSES


def _world(tmp_path):
    retry = {"max_attempts": 1, "infra_retries": 0}
    world = SaladWorld(tmp_path, stages=lambda env: [salad_stage(env, retry=retry)])
    run(world, dict(CLEAN, reason="allocation_changed"), passed=False)
    world.tick_until(lambda: world.status() == "failed")
    return world


def _entry(world, stored, *, missing=False):
    from tessera_control.campaign_receipts import build_receipt

    campaign = dict(world.row("SELECT * FROM campaigns WHERE id=?", world.campaign_id))
    with world.runner.store.runner_connection() as connection:
        if missing:
            connection.execute("UPDATE campaign_salad_attempts SET live_receipt_json=NULL")
        elif stored is not None:
            connection.execute("UPDATE campaign_salad_attempts SET live_receipt_json=?", (stored,))
        before = [
            tuple(r)
            for r in connection.execute(
                "SELECT status, settled_cents, salad_verdict FROM campaign_stage_attempts "
                "ORDER BY attempt"
            )
        ]
        receipt, _ = build_receipt(connection, campaign, campaign["status"])
        after = [
            tuple(r)
            for r in connection.execute(
                "SELECT status, settled_cents, salad_verdict FROM campaign_stage_attempts "
                "ORDER BY attempt"
            )
        ]
    assert before == after  # reporting only: building the receipt changes nothing
    (stage,) = [s for s in receipt["stages"] if s["stage_key"] == "g1"]
    return stage["attempts"][0]


def _receipt(cause):
    return json.dumps({"provider_id": None, "cancel_cause": cause})


@pytest.mark.parametrize("token", ["deadline", "budget", "guardian_unavailable", "control_refused"])
def test_a_closed_driver_cancel_class_is_reported(tmp_path, token):
    assert token in CANCEL_CAUSE_CLASSES
    world = _world(tmp_path)
    entry = _entry(world, _receipt({"class": token, "exception": None}))
    assert entry["driver_cancel_class"] == token


@pytest.mark.parametrize(
    "stored",
    [
        _receipt({"class": "not_a_closed_class"}),
        _receipt({"class": 7}),
        _receipt(None),
        _receipt("deadline"),
        json.dumps({"provider_id": None}),
        json.dumps(["deadline"]),
        "{not json",
    ],
    ids=["unknown", "non_string", "no_cause", "bare_string", "no_key", "not_object", "malformed"],
)
def test_anything_else_is_omitted(tmp_path, stored):
    world = _world(tmp_path)
    assert "driver_cancel_class" not in _entry(world, stored)


def test_a_missing_receipt_is_omitted(tmp_path):
    world = _world(tmp_path)
    assert "driver_cancel_class" not in _entry(world, None, missing=True)
