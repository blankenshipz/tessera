"""ADR 0238: the liveness bounds (heartbeat silence, missed poll) never sit below their floors.

Heartbeat silence's floor is the unseen-run gap admitted for the frame count; the per-frame
missed poll's is the worst per-frame tick interval (``frame_tick_interval_seconds``, twice that
gap, since frame rotation can move a frame from first to last). A configured bound below its
floor refuses startup with a closed reason; the defaults are the floors; the guardian assignment
carries the derived bounds; and the route deadline is still judged before either liveness
clock. Fake provider and clock only."""

from __future__ import annotations

import json

import pytest

pytest.importorskip("cryptography")
import test_guardian_startup_check as startup
from cryptography.hazmat.primitives.asymmetric import ec
from test_salad_safety_concurrent_frames import _body, _service
from test_salad_safety_service import GROUP, Provider, make_service
from test_salad_workload_jwt import ORG  # noqa: F401

from tessera_control import salad_safety_service as guardian
from tessera_control.exit_codes import CONFIG_REFUSED, OK
from tessera_control.salad_safety_service import (
    LIVENESS_BOUND_MAX_SECONDS,
    ORIGINAL_MAX_OPEN_BILLABLE_FRAMES,
    SaladSafetyService,
    frame_tick_interval_seconds,
    liveness_bounds,
    unseen_run_gap_seconds,
    validate_service_parameters,
)
from tessera_control.salad_workload_jwt import SaladWorkloadJWT

home = startup.home  # the config-check fixture: private state, credential and TLS files
good_config, write_config = startup.good_config, startup.write_config
# The original range 1..4, whose bounds and ceiling are unchanged; larger counts have their own
# ceiling (test_guardian_frame_limit_raised).
FRAMES = list(range(1, ORIGINAL_MAX_OPEN_BILLABLE_FRAMES + 1))
KEYS = {
    "heartbeat_silence_seconds": "heartbeat_silence_below_pass_gap",
    "missed_poll_seconds": "missed_poll_below_frame_interval",
}


def _floor(key, frames):
    if key == "missed_poll_seconds":
        return frame_tick_interval_seconds(frames)
    return unseen_run_gap_seconds(frames)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    monkeypatch.setattr(SaladWorkloadJWT, "refresh", lambda self: None)


def _make(tmp_path, **kwargs):
    tmp_path.chmod(0o700)
    return make_service(
        tmp_path, lambda: 100.0, ec.generate_private_key(ec.SECP256R1()), Provider(), **kwargs
    )


def test_the_gaps_are_the_documented_sixty_plus_sixteen_per_frame():
    assert [unseen_run_gap_seconds(frames) for frames in FRAMES] == [60, 76, 92, 108]


@pytest.mark.parametrize("frames", FRAMES)
def test_defaults_are_the_gap_and_the_frame_interval_for_the_frame_count(tmp_path, frames):
    gap = unseen_run_gap_seconds(frames)
    assert frame_tick_interval_seconds(frames) == 2 * gap <= LIVENESS_BOUND_MAX_SECONDS
    assert liveness_bounds(frames, None, None) == (gap, 2 * gap)
    service = _make(tmp_path, max_open_billable_frames=frames)
    try:
        assert service.heartbeat_silence_seconds == gap
        assert service.missed_poll_seconds == 2 * gap
        assert service.unseen_run_gap_seconds == gap
    finally:
        service.close()


@pytest.mark.parametrize("frames", FRAMES)
@pytest.mark.parametrize("key,reason", sorted(KEYS.items()))
def test_a_bound_below_the_gap_is_refused_everywhere_by_name(tmp_path, frames, key, reason):
    below = {key: _floor(key, frames) - 1, "max_open_billable_frames": frames}
    with pytest.raises(ValueError, match=reason):
        validate_service_parameters(**below)
    with pytest.raises(ValueError, match=reason):
        liveness_bounds(
            frames,
            below.get("heartbeat_silence_seconds"),
            below.get("missed_poll_seconds"),
        )
    tmp_path.chmod(0o700)
    with pytest.raises(ValueError, match=reason):
        _make(tmp_path, **below)
    # The old 30 s heartbeat bound, accepted before ADR 0238, is below every gap now.
    with pytest.raises(ValueError, match=reason):
        validate_service_parameters(**{key: 30, "max_open_billable_frames": frames})


@pytest.mark.parametrize("frames", FRAMES)
def test_exactly_the_gap_is_accepted_and_one_gap_is_not_a_default_for_more_frames(tmp_path, frames):
    gap = unseen_run_gap_seconds(frames)
    validate_service_parameters(
        heartbeat_silence_seconds=gap, missed_poll_seconds=2 * gap, max_open_billable_frames=frames
    )
    # The start-to-start gap alone is below the per-frame interval: refused for the missed poll.
    with pytest.raises(ValueError, match="missed_poll_below_frame_interval"):
        validate_service_parameters(missed_poll_seconds=gap, max_open_billable_frames=frames)
    poll = min(2 * gap + 0.5, LIVENESS_BOUND_MAX_SECONDS)  # four frames: exactly the ceiling
    service = _make(
        tmp_path,
        max_open_billable_frames=frames,
        heartbeat_silence_seconds=gap,
        missed_poll_seconds=poll,
    )
    try:
        assert (service.heartbeat_silence_seconds, service.missed_poll_seconds) == (gap, poll)
    finally:
        service.close()
    if frames > 1:
        # The gap that suffices for one frame is below the gap for this many.
        with pytest.raises(ValueError, match="heartbeat_silence_below_pass_gap"):
            validate_service_parameters(
                heartbeat_silence_seconds=unseen_run_gap_seconds(1),
                max_open_billable_frames=frames,
            )


@pytest.mark.parametrize("key", sorted(KEYS))
@pytest.mark.parametrize("value", [None, True, "90", float("nan"), float("inf"), -1])
def test_a_malformed_bound_is_refused(key, value):
    if value is None:
        validate_service_parameters(**{key: value})
        return
    with pytest.raises(ValueError):
        validate_service_parameters(**{key: value})


@pytest.mark.parametrize("key", sorted(KEYS))
def test_the_ceiling_is_accepted_and_above_it_is_refused(key):
    assert LIVENESS_BOUND_MAX_SECONDS >= unseen_run_gap_seconds(FRAMES[-1])
    validate_service_parameters(**{key: LIVENESS_BOUND_MAX_SECONDS})
    with pytest.raises(ValueError, match="invalid_"):
        validate_service_parameters(**{key: LIVENESS_BOUND_MAX_SECONDS + 1})


@pytest.mark.parametrize("frames", FRAMES)
@pytest.mark.parametrize(
    "silence,poll", [(None, None), (200, LIVENESS_BOUND_MAX_SECONDS), (120, None)]
)
def test_the_guardian_assignment_carries_the_derived_bounds(tmp_path, frames, silence, poll):
    provider = Provider()
    service, clock, _ = _service(
        tmp_path,
        provider,
        max_open_billable_frames=frames,
        heartbeat_silence_seconds=silence,
        missed_poll_seconds=poll,
    )
    try:
        gap = unseen_run_gap_seconds(frames)
        body = _body("a" * 32, clock[0], seconds=900, workload_seconds=300)
        service.loop()
        service.admin(body)
        service.admin(
            dict(
                operation="bind",
                reservation=body["reservation"],
                provider_id=GROUP,
                allocation_id=None,
            )
        )
        assignment = service._assignment(service._row(body["reservation"]))
        assert assignment.heartbeat_seconds == service.heartbeat_silence_seconds >= gap
        assert assignment.poll_seconds * 2 == service.missed_poll_seconds >= 2 * gap
        assert assignment.heartbeat_seconds == (silence or gap)
        assert assignment.poll_seconds * 2 == (poll or 2 * gap)
        # The armed record is the same: the guardian's own clocks are the derived ones.
        armed = json.loads(
            service.guardian.db.execute(
                "SELECT assignment FROM assignments WHERE operation=?", ("a" * 32,)
            ).fetchone()[0]
        )
        assert armed["heartbeat_seconds"] == assignment.heartbeat_seconds
        assert armed["poll_seconds"] == assignment.poll_seconds
    finally:
        service.close()


@pytest.mark.parametrize("key,reason", sorted(KEYS.items()))
def test_the_guardian_config_refuses_a_bound_below_the_gap_by_name(home, capsys, key, reason):
    for frames in (1, 4):
        floor = _floor(key, frames)
        cfg = {**good_config(home), "max_open_billable_frames": frames, key: floor - 1}
        with pytest.raises(ValueError, match=reason):
            guardian.validate_guardian_config(cfg)
        with pytest.raises(guardian.GuardianConfigRefused, match=reason):
            guardian.prepare_guardian_startup(write_config(home, cfg))
        path = write_config(home, cfg)
        assert guardian.main(["--check-config", "--config", path]) == CONFIG_REFUSED
        assert reason in capsys.readouterr().err
        assert guardian.main(["--run", "--config", path]) == CONFIG_REFUSED
        assert reason in capsys.readouterr().err
        # Exactly the floor, and the default (key absent), pass the check and a real start's checks.
        cfg[key] = floor
        path = write_config(home, cfg)
        assert guardian.main(["--check-config", "--config", path]) == OK
        capsys.readouterr()
        cfg.pop(key)
        cfg_, params, resolver = guardian.prepare_guardian_startup(write_config(home, cfg))
        resolver.close()
        assert params[key] is None


@pytest.mark.parametrize("key", sorted(KEYS))
def test_the_guardian_config_refuses_a_bound_above_the_ceiling_or_of_the_wrong_type(
    home, capsys, key
):
    for value in (LIVENESS_BOUND_MAX_SECONDS + 1, "120", True, [90]):
        cfg = {**good_config(home), key: value}
        path = write_config(home, cfg)
        assert guardian.main(["--check-config", "--config", path]) == CONFIG_REFUSED
        err = capsys.readouterr().err
        assert key.replace("_seconds", "") in err
        assert str(value) not in err or value is True
    cfg = {**good_config(home), key: LIVENESS_BOUND_MAX_SECONDS}
    assert guardian.main(["--check-config", "--config", write_config(home, cfg)]) == OK


def test_a_service_refused_for_its_bound_creates_no_state(tmp_path):
    tmp_path.chmod(0o700)
    with pytest.raises(ValueError, match="missed_poll_below_frame_interval"):
        _make(tmp_path, missed_poll_seconds=1)
    assert list(tmp_path.iterdir()) == []
    assert SaladSafetyService is guardian.SaladSafetyService


def _bound(tmp_path, frames=1, **kwargs):
    provider = Provider()
    service, clock, _ = _service(tmp_path, provider, max_open_billable_frames=frames, **kwargs)
    body = _body("a" * 32, clock[0], seconds=900, workload_seconds=300)
    service.loop()
    service.admin(body)
    service.admin(
        dict(
            operation="bind", reservation=body["reservation"], provider_id=GROUP, allocation_id=None
        )
    )
    provider.state = "running"
    clock[0] += 1
    service.loop()
    service.admin(dict(operation="heartbeat", reservation=body["reservation"]))
    return service, clock, provider, body


@pytest.mark.parametrize("frames", [1, 4])
def test_the_route_deadline_still_stops_first(tmp_path, frames):
    service, clock, provider, body = _bound(tmp_path, frames)
    try:
        # Past the route deadline AND far past every liveness bound: the deadline is the cause.
        clock[0] = body["deadline"] + 10 * LIVENESS_BOUND_MAX_SECONDS
        service.loop()
        row = service._row(body["reservation"])
        assert row["recovery"] == 1 and row["stop_cause"] == "deadline"
        assert service.guardian.status("a" * 32)["stop_cause"] == "deadline"
    finally:
        service.close()


@pytest.mark.parametrize("frames", [1, 4])
def test_silence_inside_the_deadline_is_still_a_heartbeat_silence_after_the_bound(tmp_path, frames):
    service, clock, provider, body = _bound(tmp_path, frames)
    try:
        gap = unseen_run_gap_seconds(frames)
        beat = service._row(body["reservation"])["heartbeat"]
        clock[0] = beat + gap - 1  # inside the bound: a slow healthy pass is not a silent control
        service.loop()
        assert service._row(body["reservation"])["recovery"] == 0
        clock[0] = beat + gap
        service.loop()
        row = service._row(body["reservation"])
        assert row["recovery"] == 1 and row["stop_cause"] == "heartbeat_silence"
    finally:
        service.close()
