# ruff: noqa: F811
"""ADR 0317: an input call refused because the guardian's own control fetch failed is answered
503 (``custody_transient``), so the runtime backs off and retries it. A failed verification
after the fetch (a decode or manifest mismatch) and the per-item fetch cap stay a definite 401.

Also pins an assumption the runtime backoff relies on: an output chunk refused 503 on the
guardian's failed provider read never reaches custody, so it is not charged to the custody
``chunk_calls`` retry budget (it is charged to the guardian's ``output_requests`` bound)."""

import io
from urllib.error import HTTPError

import pytest

pytest.importorskip("cryptography")
from test_guardian_transient_read_tolerance import OUTAGE
from test_salad_input_delivery import (  # noqa: F401 - fixtures
    ORIGIN,
    FakeControl,
    ask,
    build_snapshot,
    case,
    give,
    ticket_for,
    tiny_chunks,
)
from test_salad_output_custody import OUTPUT, WEIGHTS, Case

from tessera_control import salad_input_delivery
from tessera_control.salad_input_delivery import GuardianInputs
from tessera_control.salad_safety_service import custody_refusal_status


def _status(error):
    return custody_refusal_status(error, 401)


class Flaky:
    """Control that fails the next ``fail`` fetches the given way, then answers."""

    def __init__(self, control, how="unreachable", fail=1):
        self.control, self.how, self.fail = control, how, fail

    def __call__(self, request, timeout):
        if self.fail > 0:
            self.fail -= 1
            if self.how == "unreachable":
                raise ConnectionRefusedError("refused")
            if self.how == "timeout":
                raise TimeoutError("timed out")
            raise HTTPError(request.full_url, 503, "x", {}, io.BytesIO(b"{}"))
        return self.control(request, timeout)


def _guard(snapshot, opener):
    guard = GuardianInputs(ORIGIN, opener=opener, clock=lambda: 100.0)
    guard.install(
        "op", ticket_for(snapshot), expected_digest=snapshot.digest, max_bytes=1 << 30,
        deadline=1e12,
    )  # fmt: skip
    return guard


@pytest.mark.parametrize("how", ["unreachable", "timeout", "status"])
def test_a_failed_manifest_fetch_is_transient_then_served(tiny_chunks, how):
    snapshot = build_snapshot()
    guard = _guard(snapshot, Flaky(FakeControl(snapshot), how))
    with pytest.raises(ValueError, match="workload_rejected") as raised:
        guard.manifest("op")
    assert _status(raised.value) == 503
    assert guard._sessions["op"].failures == {"manifest": 1}  # still counted against the caps
    assert guard.manifest("op")["digest"] == snapshot.digest


@pytest.mark.parametrize("how", ["unreachable", "timeout", "status"])
def test_a_failed_chunk_fetch_is_transient_then_served(tiny_chunks, how):
    snapshot = build_snapshot()
    flaky = Flaky(FakeControl(snapshot), how, fail=0)
    guard = _guard(snapshot, flaky)
    guard.manifest("op")
    flaky.fail = 1
    with pytest.raises(ValueError, match="workload_rejected") as raised:
        guard.chunk("op", 0, 0, 8)
    assert _status(raised.value) == 503
    assert guard.status("op").get("bytes_served", 0) == 0
    assert guard.chunk("op", 0, 0, 8)["seq"] == 0


def test_a_chunk_that_does_not_decode_stays_401(tiny_chunks):
    snapshot = build_snapshot()
    control = FakeControl(snapshot)
    guard = _guard(snapshot, control)
    guard.manifest("op")
    control.tamper_chunk = 0
    with pytest.raises(ValueError, match="workload_rejected") as raised:
        guard.chunk("op", 0, 0, 8)
    assert _status(raised.value) == 401


@pytest.mark.parametrize("tamper", ["claimed_digest", "tamper_manifest"])
def test_a_manifest_mismatch_stays_401(tiny_chunks, tamper):
    snapshot = build_snapshot()
    control = FakeControl(snapshot)
    setattr(control, tamper, "f" * 64 if tamper == "claimed_digest" else True)
    guard = _guard(snapshot, control)
    with pytest.raises(ValueError, match="workload_rejected") as raised:
        guard.manifest("op")
    assert _status(raised.value) == 401


def test_the_per_item_cap_stays_401_without_contacting_control(tiny_chunks):
    snapshot = build_snapshot()
    flaky = Flaky(FakeControl(snapshot), fail=0)
    guard = _guard(snapshot, flaky)
    guard.manifest("op")
    flaky.fail = salad_input_delivery.MAX_FAILED_PER_ITEM
    for _ in range(salad_input_delivery.MAX_FAILED_PER_ITEM):
        with pytest.raises(ValueError) as raised:
            guard.chunk("op", 0, 0, 8)
        assert _status(raised.value) == 503
    calls = []
    guard.opener = lambda request, timeout: calls.append(1)
    with pytest.raises(ValueError, match="workload_rejected") as raised:
        guard.chunk("op", 0, 0, 8)
    assert _status(raised.value) == 401 and calls == []


def test_a_deadline_passing_during_the_fetch_stays_401(tiny_chunks):
    snapshot = build_snapshot()
    clock = [100.0]

    def slow(request, timeout):
        clock[0] = 111.0
        return FakeControl(snapshot)(request, timeout)

    guard = GuardianInputs(ORIGIN, opener=slow, clock=lambda: clock[0])
    guard.install(
        "op", ticket_for(snapshot), expected_digest=snapshot.digest, max_bytes=1 << 30,
        deadline=110.0,
    )  # fmt: skip
    with pytest.raises(ValueError, match="workload_rejected") as raised:
        guard.manifest("op")
    assert _status(raised.value) == 401


def test_the_bound_workload_sees_503_through_the_guardian_service(case):
    give(case)
    real = case.service.inputs.opener
    case.service.inputs.opener = Flaky(real)
    with pytest.raises(ValueError, match="workload_rejected") as raised:
        ask(case)
    assert _status(raised.value) == 503
    assert ask(case)["digest"] == case.snapshot.digest
    case.service.inputs.opener = Flaky(real)
    with pytest.raises(ValueError) as raised:
        ask(case, "chunk", seq=0)
    assert _status(raised.value) == 503
    assert ask(case, "chunk", seq=0)["seq"] == 0


# -- assumption pinned for the runtime's upload backoff ------------------------------------------


@pytest.fixture
def output_case(tmp_path):
    value = Case(tmp_path)
    value.service.retry_sleep = lambda _: None
    yield value
    value.service.close()


def _chunk_calls(case):
    row = case.service.custody.db.execute("SELECT SUM(chunk_calls) FROM inventories").fetchone()
    return row[0] or 0


def _output_requests(case):
    return case.service._row(case.body["reservation"])["output_requests"]


def test_a_provider_read_503_on_an_output_chunk_is_not_charged_to_chunk_calls(output_case):
    case = output_case
    assert case.begin()["granted"]
    case.chunk("weights.bin", WEIGHTS, 0)
    calls, requests = _chunk_calls(case), _output_requests(case)
    assert calls == 1
    case.provider.read_failures = OUTAGE
    for _ in range(3):
        with pytest.raises((ValueError, TimeoutError)) as raised:
            case.chunk("weights.bin", WEIGHTS, 1)
        assert _status(raised.value) == 503
    case.provider.read_failures = 0
    assert _chunk_calls(case) == calls  # never reached custody
    # It is charged to the guardian's own output request bound (ADR 0226), refused or not.
    assert _output_requests(case) == requests + 3
    case.chunk("weights.bin", WEIGHTS, 1)
    assert _chunk_calls(case) == calls + 1
    assert case.upload("output.json", OUTPUT)
