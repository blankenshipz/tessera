"""A guardian admin exchange that timed out before start is the guardian not answering.

The single-threaded guardian serves one HTTPS request per pass, so the live check's pre-start
status exchange can time out (``ServiceUnavailable`` with the closed detail ``timeout``) while the
group is created but stopped (unbilled). Input delivery retries that under the same bounded budget
as ``GuardianUnavailable``; any other exchange failure is not retried. A pre-start step that
fails only because the guardian did not answer is classified as cancel cause
``guardian_unavailable`` (not ``prestart``); its ``prestart_failure`` keeps the step's class.
Fakes only: no provider, no network.
"""

from __future__ import annotations

import pytest
from test_salad_live_check import LocalSession, drive, drive_clocked

from tessera_control.salad_live_check import (
    DELIVERY_RETRY_ATTEMPTS,
    DELIVERY_RETRY_SECONDS,
    PrestartStepError,
)
from tessera_control.salad_safety_service import ServiceUnavailable
from tessera_control.salad_server import GuardianRefused, GuardianUnavailable


def _unconfirmed(cause):
    error = PrestartStepError("input_delivery_unconfirmed")
    error.__cause__ = cause
    return error


class FlakySession(LocalSession):
    """Delivery fails with the queued errors, then succeeds."""

    def __init__(self, errors, *, clock_step=0.0):
        super().__init__()
        self.expects_input = True
        self.errors = list(errors)
        self.now = 0.0
        self.clock_step = clock_step

    def deliver_inputs(self, route):
        self.input_calls.append("deliver")
        self.now += self.clock_step
        if self.errors:
            raise self.errors.pop(0)


def test_a_timed_out_guardian_exchange_is_retried_and_the_run_starts():
    session = FlakySession(
        [_unconfirmed(ServiceUnavailable("timeout")), _unconfirmed(ServiceUnavailable("timeout"))]
    )
    receipt = drive(session)
    assert session.input_calls.count("deliver") == 3
    assert receipt["input_delivered"] is True
    assert "start" in session.actions
    assert receipt["prestart_failure"] is None
    retries = receipt["prestart_delivery_retries"]
    assert [r["exception"] for r in retries] == ["ServiceUnavailable"] * 2
    assert [r["step"] for r in retries] == ["input_delivery_unconfirmed"] * 2
    assert [r["pause_seconds"] for r in retries] == [2, 4]


def test_the_timeout_retry_is_bounded_and_classified_guardian_unavailable():
    errors = [
        _unconfirmed(ServiceUnavailable("timeout")) for _ in range(DELIVERY_RETRY_ATTEMPTS + 5)
    ]
    session = FlakySession(errors)
    receipt = drive(session)
    assert session.input_calls.count("deliver") == DELIVERY_RETRY_ATTEMPTS + 1
    assert "start" not in session.actions
    assert receipt["prestart_failure"] == {
        "class": "input_delivery_unconfirmed",
        "exception": "ServiceUnavailable",
    }
    assert len(receipt["prestart_delivery_retries"]) == DELIVERY_RETRY_ATTEMPTS
    assert receipt["cancel_cause"]["class"] == "guardian_unavailable"


def test_the_timeout_retry_window_is_bounded_in_time():
    # Each delivery takes 10 s (the exchange's own wall bound): the window allows few retries.
    errors = [_unconfirmed(ServiceUnavailable("timeout")) for _ in range(10)]
    session = FlakySession(errors, clock_step=10.0)
    receipt = drive_clocked(session, max_seconds=600)
    calls = session.input_calls.count("deliver")
    assert 1 < calls <= DELIVERY_RETRY_ATTEMPTS + 1
    spent = sum(r["pause_seconds"] for r in receipt["prestart_delivery_retries"])
    assert spent + 10.0 * (calls - 1) <= DELIVERY_RETRY_SECONDS + 10.0
    assert "start" not in session.actions
    assert receipt["cancel_cause"]["class"] == "guardian_unavailable"


@pytest.mark.parametrize(
    "cause",
    [
        ServiceUnavailable("non_200"),
        ServiceUnavailable("identity_mismatch"),
        ServiceUnavailable("malformed_response"),
        ServiceUnavailable("reset"),
        GuardianRefused("guardian_loop_unready"),
        KeyError("x"),
        None,
    ],
    ids=["non_200", "pin", "malformed", "reset", "refused", "other", "uncaused"],
)
def test_any_other_failure_is_not_retried_and_stays_prestart(cause):
    error = (
        PrestartStepError("input_delivery_unconfirmed") if cause is None else _unconfirmed(cause)
    )
    session = FlakySession([error])
    receipt = drive(session)
    assert session.input_calls.count("deliver") == 1
    assert "prestart_delivery_retries" not in receipt
    assert "start" not in session.actions
    assert receipt["cancel_cause"]["class"] == "prestart"


def test_an_exhausted_unavailable_guardian_is_classified_guardian_unavailable():
    errors = [_unconfirmed(GuardianUnavailable()) for _ in range(DELIVERY_RETRY_ATTEMPTS + 5)]
    receipt = drive(FlakySession(errors))
    assert receipt["prestart_failure"]["exception"] == "GuardianUnavailable"
    assert receipt["cancel_cause"]["class"] == "guardian_unavailable"


def test_a_ticket_mint_that_timed_out_is_classified_guardian_unavailable():
    error = PrestartStepError("ticket_mint_failed")
    error.__cause__ = ServiceUnavailable("timeout")
    receipt = drive(FlakySession([error] * (DELIVERY_RETRY_ATTEMPTS + 1)))
    assert receipt["prestart_failure"]["class"] == "ticket_mint_failed"
    assert receipt["cancel_cause"]["class"] == "guardian_unavailable"
