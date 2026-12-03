"""ADR 0235: a create refused in any server pre-send window is released at zero cents.

Each trusted-server token (credential recheck, recheck refused, guardian not ready, preflight
stale after ready) is recorded as ``salad_proxy.claim_refused`` and on an ``admission_denied``
receipt. Played back to the real campaign runner and stores, the attempt reads never sent: its
grant reconciles at 0 cents, the hold is freed and the stage retries as infrastructure. A create
that failed inside the provider call (``provider_unavailable``, claimed, no refusal record) is not
released as unsent; the attempt stays unknown with its hold kept."""

from __future__ import annotations

import pytest
from salad_campaign_fixture import salad_provider_reset, salad_stage  # noqa: F401
from test_salad_admission_denied_not_started import (
    CREATE,
    FIELD_RECEIPT,
    _claim,
    _executing,
    _field_route,
    _first,
    _held,
    _outcome,
    _world,
)

from tessera_control.salad_presend import SERVER_PRESEND

TOKENS = sorted(SERVER_PRESEND)


def _refused(world, token):
    world._append(
        "salad_proxy.claim_refused",
        dict(
            nonce=CREATE,
            route_id=world.route_state()["id"],
            operation_id=world.salad()["operation_id"],
            action="create",
            stage="use_time_recheck",
            reason="admission_denied",
            provider_call_made=False,
            detail=token,
        ),
    )


def test_the_four_server_tokens_are_the_expected_windows():
    assert len(TOKENS) == 4


@pytest.mark.parametrize("token", TOKENS)
def test_a_server_presend_refusal_is_released_at_zero_and_the_slot_freed(tmp_path, token):
    world = _world(tmp_path)
    _executing(world)
    held = _held(world)
    assert held > 0
    _claim(world)
    _refused(world, token)
    receipt = {**FIELD_RECEIPT, "proxy_presend": token, "proxy_error_type": "InjectedFault"}
    _field_route(world, receipt)
    _outcome(world)
    world.tick_until(lambda: world.attempt()["attempt"] == 2)
    attempt = _first(world)
    assert attempt["status"] == "failed_transient"
    assert attempt["failure_class"] == "infra_salad_create_not_sent"
    assert attempt["settled_cents"] == 0
    grant = world.row("SELECT * FROM execution_grants WHERE id=?", attempt["grant_id"])
    assert grant["status"] == "reconciled" and grant["settlement_cents"] == 0
    event = world.events("execution.grant_reconciled_unclaimed")[-1]
    assert event["settlement_cents"] == 0 and event["provider_termination_inferred"] is False
    assert world.status() == "running"
    assert not world.events("campaign.blocked")
    assert _held(world) <= held


@pytest.mark.parametrize("token", TOKENS)
def test_a_server_presend_token_with_no_refusal_record_is_not_released(tmp_path, token):
    """The token on the receipt alone proves nothing: only the recorded refusal does."""
    world = _world(tmp_path)
    _executing(world)
    _claim(world)
    receipt = {**FIELD_RECEIPT, "proxy_presend": token, "proxy_error_type": "InjectedFault"}
    _field_route(world, receipt)
    _outcome(world)
    held = _held(world)
    world.tick(6)
    assert _first(world)["status"] == "unknown" and _first(world)["settled_cents"] is None
    assert _held(world) == held
    assert not world.events("execution.grant_reconciled_unclaimed")


def test_a_create_that_failed_inside_the_provider_call_is_not_released(tmp_path):
    world = _world(tmp_path)
    _executing(world)
    _claim(world)
    receipt = {
        **FIELD_RECEIPT,
        "proxy_reason": "provider_unavailable",
        "proxy_request_kind": "create",
        "proxy_detail": "timeout",
    }
    _field_route(world, receipt)
    _outcome(world)
    held = _held(world)
    world.tick(6)
    attempt = _first(world)
    assert attempt["status"] == "unknown" and attempt["settled_cents"] is None
    assert world.status() == "blocked"
    assert _held(world) == held
    assert not world.events("execution.grant_reconciled_unclaimed")
