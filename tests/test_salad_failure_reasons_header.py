"""ADR 0317: every guardian JSON reply advertises the workload failure reasons it accepts in a
response header, so a runtime sends ``input_fetch`` only to a guardian that knows it. The reply
bodies stay closed and unchanged (older runtimes check their exact keys)."""

import io
import json
from http.client import HTTPResponse

import pytest

from tessera_control.salad_safety_service import SafetyHandler
from tessera_control.salad_workload_contract import (
    WORKLOAD_FAILURE_REASONS,
    WORKLOAD_REASONS_HEADER,
    WORKLOAD_REASONS_HEADER_VALUE,
)


class _Sock:
    def __init__(self, raw):
        self.raw = raw

    def makefile(self, *args, **kwargs):
        return io.BytesIO(self.raw)


def _replied(status, value):
    handler = SafetyHandler.__new__(SafetyHandler)
    handler.wfile = io.BytesIO()
    handler.request_version = "HTTP/1.1"
    handler.requestline = "POST /v1/workload/begin-once HTTP/1.1"
    handler.client_address = ("127.0.0.1", 0)
    handler._reply(status, value)
    response = HTTPResponse(_Sock(handler.wfile.getvalue()))
    response.begin()
    return response


@pytest.mark.parametrize(
    "status,value",
    [(200, {"schema": "tessera.begin-once.v1", "granted": True}),
     (401, {"error": "request_rejected"}), (503, {"error": "request_rejected"})],
)  # fmt: skip
def test_every_reply_advertises_the_accepted_failure_reasons(status, value):
    response = _replied(status, value)
    assert response.status == status
    assert response.getheader(WORKLOAD_REASONS_HEADER) == WORKLOAD_REASONS_HEADER_VALUE
    assert json.loads(response.read()) == value  # the body carries nothing new


def test_the_advertised_value_is_exactly_the_accepted_reasons():
    named = WORKLOAD_REASONS_HEADER_VALUE.split(" ")
    assert tuple(named) == WORKLOAD_FAILURE_REASONS and "input_fetch" in named
    assert len(WORKLOAD_REASONS_HEADER_VALUE) <= 1024  # the runtime reads no longer value
