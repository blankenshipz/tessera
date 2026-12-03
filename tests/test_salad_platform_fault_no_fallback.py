"""A platform fault before the create is sent is never a class-fallback trigger (ADR 0235).

A certificate failure or our own fault before connecting fails the same way on every class and
candidate, so ``prestart_failure`` returns None for it even when the receipt also carries the
create rejection that would otherwise read ``create_rejected``. An ordinary not-sent create
(same receipt, no ``platform_fault``) still moves to the next class.
"""

from __future__ import annotations

import pytest
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_campaign_class_fallback import _attempts, _route_effects, _stop_reason, _world

from tessera_control import campaign_class_fallback as class_fallback
from tessera_control.campaign_providers import get_provider
from tessera_control.salad_presend import PLATFORM_FAULTS

FAULTS = sorted(PLATFORM_FAULTS)


def _receipt(detail, *, platform_fault):
    return {
        "schema": "tessera.salad.live-check.v1",
        "status": "failed",
        "reason": "create_not_sent_platform_fault" if platform_fault else "create_not_sent",
        "stop_confirmed": True,
        "prestart_failure": None,
        "create_rejection": {"status": 0, "detail": detail},
        "platform_fault": detail if platform_fault else None,
    }


def _record(world, receipt) -> None:
    row = world.salad()
    world.env.store.mark_salad_executing(world.worker, row["attempt_id"], world.key("executing"))
    world.claim("create")
    _route_effects(world, "create")
    world.terminate_route()
    world.observe_exit()
    world.env.store.record_salad_outcome(
        world.worker,
        row["attempt_id"],
        world.key("outcome"),
        dict(route_id=row["route_id"], live_receipt=receipt),
    )


def _classify(world):
    row = world.salad()
    attempt = {"id": row["attempt_id"], "campaign_id": world.campaign_id}
    with world.env.store.runner_connection() as connection:
        return get_provider("salad").prestart_failure(connection, attempt)


@pytest.mark.parametrize("detail", FAULTS)
def test_a_platform_fault_with_a_create_rejection_is_not_a_prestart_failure(tmp_path, detail):
    world = _world(tmp_path)
    world.to_route_started()
    _record(world, _receipt(detail, platform_fault=True))
    assert _classify(world) is None


@pytest.mark.parametrize("detail", FAULTS)
def test_the_same_receipt_without_the_fault_is_create_rejected(tmp_path, detail):
    world = _world(tmp_path)
    world.to_route_started()
    _record(world, _receipt(detail, platform_fault=False))
    assert _classify(world) == "create_rejected"


def test_an_ordinary_create_not_sent_moves_to_the_next_class(tmp_path):
    world = _world(tmp_path)
    world.to_route_started()
    _record(world, _receipt("connect_refused", platform_fault=False))
    world.tick_until_phase("awaiting_charge")
    world.record_charge(0)
    world.tick_until(lambda: len(_attempts(world)) == 2)
    assert _attempts(world)[0]["failure_detail"] == "create_rejected"
    assert len(world.events(class_fallback.EVENT)) == 1


@pytest.mark.parametrize("detail", FAULTS)
def test_a_platform_fault_never_advances_to_another_class(tmp_path, detail):
    world = _world(tmp_path)
    world.to_route_started()
    _record(world, _receipt(detail, platform_fault=True))
    world.tick_until_phase("awaiting_charge")
    world.record_charge(0)
    world.tick_until(lambda: world.status() == "failed")
    assert len(_attempts(world)) == 1
    assert world.events(class_fallback.EVENT) == []
    assert _attempts(world)[0]["failure_detail"] != "create_rejected"
    assert not _stop_reason(world).endswith(class_fallback.EXHAUSTED)
