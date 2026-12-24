"""P2-F: a start whose own reads failed was never sent; a start whose POST was tried may have been.

Transport (connection double) and live check (session double) only: no network, no provider."""

from __future__ import annotations

import pytest
from test_salad_http import _fresh, _read_start, group
from test_salad_live_check import drive_clocked
from test_salad_unsent_start_retry import REFUSED, RefusedStartSession

from tessera_control import salad_live_check
from tessera_control.salad_http import START_READ_KIND, START_READ_RETRIES
from tessera_control.salad_server import TrustedSaladServer

ROUTE = {"allocation_id": None}


def _posts(factory):
    return sum(1 for call in factory.calls if call[1].endswith("/start"))


def _receipt(result):
    """The route receipt the trusted server records for a transport result."""
    return TrustedSaladServer.readback(result, ROUTE).model_dump(mode="json")


# -- the transport's reads all fail ------------------------------------------------------------


@pytest.mark.parametrize(
    "reads",
    [
        [TimeoutError("read")] * (1 + START_READ_RETRIES),
        [(503, b"{}")] * (1 + START_READ_RETRIES),
        [ConnectionResetError("reset")] * (1 + START_READ_RETRIES),
        [(403, b"{}")],  # definite: not repeated
        [_fresh()] * 30,  # read, but never settled
    ],
    ids=["timeout", "5xx", "reset", "403", "unsettled"],
)
def test_reads_that_end_a_start_prove_it_was_never_sent(reads):
    result, factory, _ = _read_start(reads, ticks=10_000)
    assert _posts(factory) == 0
    assert result.status == "unknown" and result.request_kind == START_READ_KIND

    session = RefusedStartSession(0, sent=_receipt(result))
    receipt = drive_clocked(session)
    assert receipt["status"] != "passed"
    assert receipt["start_refused_before_call"] == salad_live_check.START_READS_FAILED
    assert receipt["prestart_failure"]["class"] == "start_failed"
    # Never latched or stamped as started, never sent again, and the exact group is cancelled.
    assert receipt["prestart_timestamps"]["start"] is None and "running_latch" not in receipt
    assert session.actions.count("start") == 1 and "start_refused_retries" not in receipt
    assert session.cancelled


# -- the POST was attempted --------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [TimeoutError("post"), ConnectionResetError("reset"), (503, b"{}"), (302, b"")],
    ids=["timeout", "reset", "5xx", "redirect"],
)
def test_an_ambiguous_post_stays_possibly_sent(answer):
    result, factory, _ = _read_start([group(), answer])
    assert _posts(factory) == 1  # single send: never repeated by the transport
    assert result.status == "unknown" and result.request_kind != START_READ_KIND

    session = RefusedStartSession(0, sent=_receipt(result))
    receipt = drive_clocked(session)
    assert "start_refused_before_call" not in receipt
    assert receipt["prestart_timestamps"]["start"] is not None
    assert session.actions.count("start") == 1


# -- the proof is exact ------------------------------------------------------------------------

READ_FAILED = dict(
    REFUSED,
    proxy_reason="provider_unavailable",
    proxy_presend=None,
    proxy_detail="timeout",
    proxy_error_type=None,
    proxy_request_kind=START_READ_KIND,
)


def _state(*receipts, action="start"):
    return {
        "effects": [{"id": "e1", "action": action}],
        "receipts": [dict(r, effect_id="e1") for r in receipts],
    }


def test_only_a_receipt_with_no_trace_of_a_send_counts():
    read = salad_live_check._start_refused_before_call
    assert read(_state(READ_FAILED)) == salad_live_check.START_READS_FAILED
    for change in (
        dict(proxy_request_kind="other"),
        dict(proxy_request_kind=None),
        dict(provenance="synthetic"),
        dict(state="stopped"),
        dict(response_status=202),
        dict(request_id="req-1"),
        dict(provider_id="group-1"),
        dict(allocation_id="alloc-1"),
        dict(termination_confirmed=True),
        dict(evidence=[{"kind": "x"}]),
    ):
        assert read(_state(dict(READ_FAILED, **change))) is None, change
        assert read(_state(dict(READ_FAILED, **change), READ_FAILED)) is None, change
    assert read(_state(READ_FAILED, action="observe")) is None
    assert read(_state()) is None
