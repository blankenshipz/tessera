"""``max_open_billable_frames`` above the original 1..4 range, up to MAX_OPEN_BILLABLE_FRAMES_LIMIT.

Counts 1..4 keep every default, ceiling and charge they had. Larger counts scale the pass gap and
the liveness clocks, refuse anything past their own ceiling, and charge the per-frame tick
interval at admission. Fake provider only; no network."""

from __future__ import annotations

import pytest

pytest.importorskip("cryptography")
import test_guardian_startup_check as startup
from cryptography.hazmat.primitives.asymmetric import ec
from test_salad_safety_concurrent_frames import (
    _bind,
    _body,
    _count,
    _refusals,
    _reserve,
    _service,
    _status,
)
from test_salad_safety_service import Provider, make_service

from tessera_control import salad_safety_service as guardian
from tessera_control.exit_codes import CONFIG_REFUSED, OK
from tessera_control.salad_safety_service import (
    IPC_PASS_CALL_LIMIT,
    IPC_PASS_DRAIN_SECONDS,
    LIVENESS_BOUND_CEILING_SECONDS,
    LIVENESS_BOUND_MAX_SECONDS,
    MAX_OPEN_BILLABLE_FRAMES_LIMIT,
    ORIGINAL_MAX_OPEN_BILLABLE_FRAMES,
    UNSEEN_RUN_GAP_SECONDS,
    admission_gap_seconds,
    frame_tick_interval_seconds,
    liveness_bound_max_seconds,
    liveness_bounds,
    unseen_run_gap_seconds,
    validate_service_parameters,
)
from tessera_control.salad_workload_jwt import SaladWorkloadJWT

home = startup.home  # the config-check fixture: private state, credential and TLS files
good_config, write_config = startup.good_config, startup.write_config
LIMIT = MAX_OPEN_BILLABLE_FRAMES_LIMIT
KEYS = ("heartbeat_silence_seconds", "missed_poll_seconds")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    monkeypatch.setattr(SaladWorkloadJWT, "refresh", lambda self: None)


def _operation(index):
    return format(index + 1, "032x")


# -- the limit itself ------------------------------------------------------------------------


def test_the_limit_is_sixteen_and_the_original_range_is_four():
    assert LIMIT == 16
    assert ORIGINAL_MAX_OPEN_BILLABLE_FRAMES == 4


@pytest.mark.parametrize("frames", [1, 4, 5, LIMIT])
def test_counts_up_to_the_limit_are_accepted(tmp_path, frames):
    validate_service_parameters(max_open_billable_frames=frames)
    service, _, _ = _service(tmp_path, max_open_billable_frames=frames)
    try:
        assert service.max_open_billable_frames == frames
    finally:
        service.close()


@pytest.mark.parametrize("value", [0, LIMIT + 1, -1, True, False, 16.0, "16", None])
def test_counts_outside_the_limit_are_refused(tmp_path, value):
    with pytest.raises(ValueError, match="invalid_max_open_billable_frames"):
        validate_service_parameters(max_open_billable_frames=value)
    tmp_path.chmod(0o700)
    with pytest.raises(ValueError, match="invalid_max_open_billable_frames"):
        make_service(
            tmp_path,
            lambda: 100.0,
            ec.generate_private_key(ec.SECP256R1()),
            Provider(),
            max_open_billable_frames=value,
        )


def test_the_config_check_accepts_the_limit_and_refuses_one_more(home, capsys):
    cfg = {**good_config(home), "max_open_billable_frames": LIMIT}
    assert guardian.main(["--check-config", "--config", write_config(home, cfg)]) == OK
    for value in (LIMIT + 1, 0, True):
        cfg = {**good_config(home), "max_open_billable_frames": value}
        path = write_config(home, cfg)
        assert guardian.main(["--check-config", "--config", path]) == CONFIG_REFUSED
        assert "max_open_billable_frames" in capsys.readouterr().err


# -- counts 1..4 are byte-for-byte what they were ---------------------------------------------


def test_the_original_range_keeps_its_gaps_ticks_ceiling_and_charge():
    original = range(1, ORIGINAL_MAX_OPEN_BILLABLE_FRAMES + 1)
    assert [unseen_run_gap_seconds(n) for n in original] == [60, 76, 92, 108]
    assert [frame_tick_interval_seconds(n) for n in original] == [120, 152, 184, 216]
    assert [liveness_bounds(n, None, None) for n in original] == [
        (60.0, 120.0),
        (76.0, 152.0),
        (92.0, 184.0),
        (108.0, 216.0),
    ]
    assert [admission_gap_seconds(n) for n in original] == [60, 76, 92, 108]
    assert LIVENESS_BOUND_MAX_SECONDS == 216
    assert [liveness_bound_max_seconds(n) for n in original] == [216] * 4
    assert UNSEEN_RUN_GAP_SECONDS == 60
    # The IPC drain is per pass and unchanged by the count.
    assert (IPC_PASS_DRAIN_SECONDS, IPC_PASS_CALL_LIMIT) == (16, 64)


@pytest.mark.parametrize("frames", range(1, ORIGINAL_MAX_OPEN_BILLABLE_FRAMES + 1))
@pytest.mark.parametrize("key", KEYS)
def test_the_original_range_still_refuses_a_bound_above_216(frames, key):
    kwargs = {"max_open_billable_frames": frames}
    validate_service_parameters(**kwargs, **{key: LIVENESS_BOUND_MAX_SECONDS})
    with pytest.raises(ValueError, match="invalid_"):
        validate_service_parameters(**kwargs, **{key: LIVENESS_BOUND_MAX_SECONDS + 1})
    # A value only a larger count admits is still refused here.
    with pytest.raises(ValueError, match="invalid_"):
        validate_service_parameters(**kwargs, **{key: LIVENESS_BOUND_CEILING_SECONDS})


# -- counts above 4 ------------------------------------------------------------------------------


@pytest.mark.parametrize("frames", range(ORIGINAL_MAX_OPEN_BILLABLE_FRAMES + 1, LIMIT + 1))
def test_larger_counts_have_self_consistent_default_bounds(tmp_path, frames):
    gap = unseen_run_gap_seconds(frames)
    assert gap == 60 + 16 * (frames - 1)
    tick = frame_tick_interval_seconds(frames)
    assert tick == 2 * gap  # never clamped below twice the gap
    ceiling = liveness_bound_max_seconds(frames)
    assert tick <= ceiling <= LIVENESS_BOUND_CEILING_SECONDS
    assert ceiling > LIVENESS_BOUND_MAX_SECONDS
    assert liveness_bounds(frames, None, None) == (gap, tick)
    # Above the original range admission charges the whole per-frame tick interval.
    assert admission_gap_seconds(frames) == tick
    assert admission_gap_seconds(frames) > admission_gap_seconds(frames - 1)
    for key in KEYS:
        validate_service_parameters(max_open_billable_frames=frames, **{key: ceiling})
        with pytest.raises(ValueError, match="invalid_"):
            validate_service_parameters(max_open_billable_frames=frames, **{key: ceiling + 1})
    with pytest.raises(ValueError, match="heartbeat_silence_below_pass_gap"):
        validate_service_parameters(
            max_open_billable_frames=frames, heartbeat_silence_seconds=gap - 1
        )
    with pytest.raises(ValueError, match="missed_poll_below_frame_interval"):
        validate_service_parameters(max_open_billable_frames=frames, missed_poll_seconds=tick - 1)


def test_the_widest_bounds_are_at_the_limit():
    assert unseen_run_gap_seconds(LIMIT) == 300
    assert frame_tick_interval_seconds(LIMIT) == 600
    assert LIVENESS_BOUND_CEILING_SECONDS == 600
    assert admission_gap_seconds(LIMIT) == 600


def test_the_service_at_the_limit_uses_the_scaled_bounds(tmp_path):
    service, clock, _ = _service(tmp_path, max_open_billable_frames=LIMIT)
    try:
        assert service.unseen_run_gap_seconds == 300
        assert (service.heartbeat_silence_seconds, service.missed_poll_seconds) == (300, 600)
        assert service.admission_gap_seconds == 600
        status = _status(service, _reserve(service, clock, _operation(0)))
        assert status["max_open_billable_frames"] == LIMIT
        assert status["unseen_run_gap_seconds"] == 300
    finally:
        service.close()


@pytest.mark.parametrize("frames", [5, 7, LIMIT])
def test_reserve_refuses_once_open_frames_reach_the_count(tmp_path, frames):
    service, clock, _ = _service(tmp_path, max_open_billable_frames=frames)
    try:
        for index in range(frames):  # ambiguous creates: no provider id, every one counts
            _reserve(service, clock, _operation(index))
        assert _refusals(service) == []
        assert _count(service) == frames
        extra = _body(_operation(frames), clock[0])
        service.loop()
        with pytest.raises(ValueError, match="single_operation_orphan_exposure"):
            service.admin(extra)
        assert _refusals(service) == [(extra["reservation"], _operation(frames), frames, frames)]
        assert _count(service) == frames
    finally:
        service.close()


# 10 cents at 1 $/h buy 360 s. A 10 s run fits with the 108 s gap at four frames and the 344 s
# tick interval at eight; at nine the 376 s tick interval does not fit, although its 188 s pass gap
# alone would.
@pytest.mark.parametrize(
    "frames,admitted", [(4, True), (5, True), (8, True), (9, False), (16, False)]
)
def test_admission_above_four_charges_the_frame_tick_interval(tmp_path, frames, admitted):
    provider = Provider()
    provider.rate = "1"
    service, clock, _ = _service(tmp_path, provider, max_open_billable_frames=frames)
    try:
        if admitted:
            _reserve(service, clock, _operation(0), seconds=10)
        else:
            with pytest.raises(ValueError, match="budget_insufficient"):
                _reserve(service, clock, _operation(0), seconds=10)
            assert 10 + unseen_run_gap_seconds(frames) <= 360  # the pass gap alone would fit
    finally:
        service.close()


@pytest.mark.parametrize("frames,backdate", [(4, 108), (5, 248), (LIMIT, 600)])
def test_backdated_accrual_uses_the_admission_charge(tmp_path, frames, backdate):
    service, clock, provider = _service(tmp_path, max_open_billable_frames=frames)
    try:
        provider.state = "running"  # no earlier poll saw it not running
        body = _reserve(service, clock, _operation(0), seconds=300, workload_seconds=60)
        _bind(service, body)
        clock[0] += 1
        service.loop()
        assert service._row(body["reservation"])["first_running_at"] == clock[0] - backdate
    finally:
        service.close()
