"""Pre-send receipt diagnostics of the live check (ADR 0235).

The ``create_dispatched`` stamp, the early stop for a create the trusted server refused before
its provider call, and the receipt reason of a create that was not sent. Isolated orchestration
(fake sessions) only; no provider.
"""

import itertools

import pytest
from test_salad_live_check import LocalSession

from tessera_control.salad_live_check import PRESTART_STEPS, _drive
from tessera_control.salad_presend import (
    PLATFORM_FAULT_REASON,
    PLATFORM_FAULTS,
    SERVER_PRESEND,
    TRANSPORT_PRESEND,
)


class CreateReceipt(LocalSession):
    """A session whose create reply carries one scripted receipt (None: no receipts)."""

    def __init__(self, receipt=None):
        super().__init__()
        self.create_receipt = receipt

    def dispatch(self, route, action):
        state = super().dispatch(route, action)
        if action == "create" and self.create_receipt is not None:
            state["receipts"] = [self.create_receipt]
        return state


def drive(session, *, max_polls=2):
    ticks = itertools.count(1)
    return _drive(
        session,
        route_id="exact-route",
        source_revision="a" * 40,
        max_seconds=10,
        max_polls=max_polls,
        sleep=lambda _: None,
        clock=lambda: 0,
        wall_clock=lambda: next(ticks),
    )


def not_sent(detail):
    return {
        "proxy_reason": "request_not_sent",
        "provider_rejection": {"status": 0, "title": "not sent", "detail": detail},
    }


def test_create_dispatched_is_a_prestart_step_listed_before_create():
    assert PRESTART_STEPS.index("create_dispatched") < PRESTART_STEPS.index("create")


def test_create_dispatched_is_stamped_before_create():
    receipt = drive(LocalSession())
    stamps = receipt["prestart_timestamps"]
    assert set(stamps) == set(PRESTART_STEPS)
    assert stamps["create_dispatched"] is not None
    assert stamps["create"] is not None
    assert stamps["create_dispatched"] < stamps["create"]


@pytest.mark.parametrize("token", sorted(SERVER_PRESEND))
def test_server_refusal_before_the_call_stops_without_polling_or_create_stamp(token):
    session = CreateReceipt({"proxy_reason": "admission_denied", "proxy_presend": token})
    receipt = drive(session)
    assert receipt["create_refused_before_call"] == token
    assert receipt["status"] != "passed"
    assert receipt["prestart_timestamps"]["create"] is None
    assert receipt["prestart_timestamps"]["bound"] is None
    assert receipt["prestart_timestamps"]["create_dispatched"] is not None
    # Only the fencing stop (and its reconcile read) follows the create: no group poll.
    assert session.actions[:2] == ["create", "stop"]
    assert "start" not in session.actions
    assert session.actions.count("create") == 1
    assert session.cancelled


@pytest.mark.parametrize(
    "created",
    [
        {"proxy_reason": "admission_denied", "proxy_presend": sorted(TRANSPORT_PRESEND)[0]},
        {"proxy_reason": "admission_denied", "proxy_presend": "unknown_token"},
        {"proxy_reason": "admission_denied"},
        {"proxy_reason": "admission_denied", "proxy_presend": None},
        {"proxy_reason": "other_reason", "proxy_presend": "recheck_refused"},
        {"proxy_presend": "recheck_refused"},
    ],
)
def test_other_receipts_do_not_take_the_early_stop(created):
    session = CreateReceipt(created)
    receipt = drive(session)
    assert receipt["create_refused_before_call"] is None
    assert receipt["prestart_timestamps"]["create"] is not None
    assert session.actions[:2] == ["create", "observe"]


@pytest.mark.parametrize("detail", sorted(PLATFORM_FAULTS))
def test_not_sent_platform_fault_is_named_on_the_receipt(detail):
    session = CreateReceipt(not_sent(detail))
    receipt = drive(session)
    assert receipt["status"] == "inconclusive"
    assert receipt["reason"] == PLATFORM_FAULT_REASON == "create_not_sent_platform_fault"
    assert receipt["platform_fault"] == detail
    assert "start" not in session.actions
    assert session.cancelled


@pytest.mark.parametrize("detail", ["connect_refused", "dns_failure", "unknown_token", None])
def test_not_sent_without_a_platform_fault_is_plain_not_sent(detail):
    receipt = drive(CreateReceipt(not_sent(detail)))
    assert receipt["reason"] == "create_not_sent"
    assert receipt["platform_fault"] is None


@pytest.mark.parametrize("status", [400, 403, 429, 500])
@pytest.mark.parametrize("detail", [None, "connect_refused", "tls_verify_failed", "local_fault"])
def test_a_nonzero_status_is_a_provider_rejection_whatever_the_detail(status, detail):
    created = {
        "proxy_reason": "provider_rejected_request",
        "provider_rejection": {"status": status, "title": "rejected", "detail": detail},
    }
    receipt = drive(CreateReceipt(created))
    assert receipt["reason"] == "provider_rejected_request"
    assert receipt["platform_fault"] is None
