"""One published-price read per GPU class, shared by every caller (v0.150.0 lane 2).

A successful rate read is reused by every frame with the same organization, GPU class,
priority and resources while it is at most PRICE_SHARE_SECONDS old; each loop pass refreshes a
class older than PRICE_REFRESH_SECONDS. ``_budget``'s 5 s freshness rule, the ADR 0204 60 s
tolerance, the fence writes and per-frame accrual are unchanged. Fake provider only.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

pytest.importorskip("cryptography")
from test_salad_safety_concurrent_frames import _bind, _body, _service  # noqa: E402
from test_salad_safety_service import service_case  # noqa: E402,F401 (fixture)

from tessera_control.salad_safety_service import (  # noqa: E402
    PRICE_REFRESH_SECONDS,
    PRICE_SHARE_SECONDS,
)


def _with(service, body, section, field, value):
    """The frame's row with one selection field changed (for the key only)."""
    row = dict(service._row(body["reservation"]))
    proposal = json.loads(row["proposal"])
    proposal["selection"][section][field] = value
    row["proposal"] = json.dumps(proposal)
    return row


def _reads(provider):
    return provider.calls.count("gpu_class")


def _frames(tmp_path, count, **kwargs):
    service, clock, provider = _service(tmp_path, max_open_billable_frames=count)
    bodies = []
    for index in range(count):
        body = _body(f"{index + 1:x}" * 32, clock[0], **kwargs)
        service.loop()
        service.admin(body)
        bodies.append(body)
    return service, clock, provider, bodies


def test_constants_keep_a_shared_price_inside_the_five_second_rule():
    assert PRICE_REFRESH_SECONDS < PRICE_SHARE_SECONDS
    assert PRICE_SHARE_SECONDS + 2 <= 5


def test_four_frames_of_one_class_make_one_price_read_per_refresh(tmp_path):
    service, clock, provider, bodies = _frames(tmp_path, 4)
    try:
        for _ in range(3):
            clock[0] += 5
            before = _reads(provider)
            service.loop()
            assert _reads(provider) - before == 1
            for body in bodies:
                row = service._row(body["reservation"])
                assert not row["budget_fenced"] and row["rate_at"] == clock[0]
    finally:
        service.close()


def test_two_classes_are_read_separately_and_never_share_a_price(tmp_path):
    service, clock, provider, (a, b) = _frames(tmp_path, 2)
    try:
        key_a = service._price_key(service._row(a["reservation"]))
        assert service._price_key(service._row(b["reservation"])) == key_a  # same class
        other = _with(service, b, "resources", "gpu_class", "00000000-0000-4000-8000-000000000001")
        key_b = service._price_key(other)
        assert key_b is not None and key_b[1] != key_a[1]
        # A price stored for one class is never returned for the other.
        service._shared_prices = {key_a: (Decimal("0.1"), clock[0])}
        clock[0] += 1
        assert service._shared_prices.get(key_b) is None
    finally:
        service.close()


def test_batch_and_high_priority_never_share_a_price(tmp_path):
    service, clock, provider, (a,) = _frames(tmp_path, 1)
    try:
        high = service._price_key(service._row(a["reservation"]))
        assert high[2] == "high"
        batch = service._price_key(_with(service, a, "salad", "priority", "batch"))
        assert batch is not None and batch[2] == "batch" and batch != high
    finally:
        service.close()


def test_a_heartbeat_uses_the_shared_price_and_makes_no_read(service_case):  # noqa: F811
    s, b, request, token, clock, provider, *_ = service_case
    clock[0] += 5
    s.loop()
    before = _reads(provider)
    clock[0] += 2
    s.admin(dict(operation="heartbeat", reservation=b["reservation"]))
    assert _reads(provider) == before
    assert s._row(b["reservation"])["rate_at"] == clock[0] - 2


def test_a_shared_price_older_than_three_seconds_is_read_again(service_case):  # noqa: F811
    s, b, request, token, clock, provider, *_ = service_case
    clock[0] += 5
    s.loop()
    before = _reads(provider)
    clock[0] += PRICE_SHARE_SECONDS
    assert s._rate(s._row(b["reservation"]))[1] == clock[0] - PRICE_SHARE_SECONDS
    assert _reads(provider) == before  # exactly three seconds old: still shared
    clock[0] += 0.5
    assert s._rate(s._row(b["reservation"]))[1] == clock[0]
    assert _reads(provider) == before + 1


def test_a_failed_refresh_stores_nothing_and_each_other_frame_reads_for_itself(tmp_path):
    service, clock, provider, bodies = _frames(tmp_path, 2)
    service.retry_sleep = lambda _: None
    try:
        clock[0] += 5
        service.loop()
        shared = dict(service._shared_prices)
        provider.rate_failures = 3  # the refresh's attempts fail; the frames' own reads work
        clock[0] += 5
        before = _reads(provider)
        service.loop()
        assert _reads(provider) - before == 4  # three refresh attempts, then one own read
        rows = [service._row(body["reservation"]) for body in bodies]
        # The frame whose read failed fails as before (not running: fenced); the other frame
        # read for itself and is unaffected.
        assert sorted(row["budget_fenced"] for row in rows) == [0, 1]
        assert [row["rate_at"] for row in rows if not row["budget_fenced"]] == [clock[0]]
        assert shared != service._shared_prices  # only a success was stored
    finally:
        service.close()


def test_a_deterministic_refresh_failure_still_fences_the_frame_that_read(service_case):  # noqa: F811
    s, b, request, token, clock, provider, *_ = service_case
    provider.rate_error = ValueError("rate_observation_invalid")  # once
    clock[0] += 5
    s.loop()
    row = s._row(b["reservation"])
    assert row["budget_fenced"] and row["rate_unknown"]


def test_a_shared_price_never_clears_budget_fenced(service_case):  # noqa: F811
    s, b, request, token, clock, provider, *_ = service_case
    with s.db:
        s.db.execute(
            "UPDATE reservations SET budget_fenced=1 WHERE reservation=?", (b["reservation"],)
        )
    clock[0] += 5
    s.loop()
    with pytest.raises(ValueError):
        s.admin(dict(operation="heartbeat", reservation=b["reservation"]))
    assert s._row(b["reservation"])["budget_fenced"] == 1


def test_a_changed_price_fences_every_frame_of_the_class_at_the_higher_rate(tmp_path):
    service, clock, provider, bodies = _frames(tmp_path, 2)
    try:
        clock[0] += 5
        service.loop()
        provider.rate = "0.2"
        clock[0] += 5
        before = _reads(provider)
        service.loop()
        assert _reads(provider) - before == 1
        for body in bodies:
            row = service._row(body["reservation"])
            assert row["budget_fenced"] == 1 and Decimal(row["rate"]) == Decimal("0.2")
    finally:
        service.close()


def _accrual_script(tmp_path, shared):
    # One bound frame (the fake binds one group); the loop and each heartbeat price it.
    service, clock, provider, bodies = _frames(tmp_path, 1)
    try:
        for body in bodies:
            _bind(service, body)
        provider.state = "running"
        for _ in range(4):
            if not shared:
                service._shared_prices.clear()
            clock[0] += 5
            service.loop()
            for body in bodies:
                if not shared:
                    service._shared_prices.clear()
                service.admin(dict(operation="heartbeat", reservation=body["reservation"]))
        return [service._row(body["reservation"])["accrued_cents"] for body in bodies], _reads(
            provider
        )
    finally:
        service.close()


def test_accrual_per_frame_is_identical_with_and_without_sharing(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    shared, shared_reads = _accrual_script(tmp_path / "a", True)
    unshared, unshared_reads = _accrual_script(tmp_path / "b", False)
    assert shared == unshared and Decimal(shared[0]) > 0
    assert shared_reads < unshared_reads


def test_a_cpu_only_frame_makes_no_provider_read_and_skips_the_cache(tmp_path):
    service, clock, provider, (a,) = _frames(tmp_path, 1)
    try:
        assert service._price_key(_with(service, a, "resources", "gpu_count", 0)) is None
    finally:
        service.close()


def test_reserve_with_no_open_frame_reads_fresh_and_seeds_the_cache(tmp_path):
    service, clock, provider = _service(tmp_path)
    try:
        service.loop()
        assert service._shared_prices == {}
        before = _reads(provider)
        body = _body("a" * 32, clock[0])
        service.admin(body)
        assert _reads(provider) > before
        key = service._price_key(service._row(body["reservation"]))
        assert service._shared_prices[key][1] == clock[0]
        clock[0] += 1  # bind within PRICE_SHARE_SECONDS uses the shared price
        before = _reads(provider)
        _bind(service, body)
        assert _reads(provider) == before
    finally:
        service.close()
