"""ADR 0332: a bound frame that has not yet run tolerates a brief rate-read outage.

Before v0.150.5 a single transient published-rate read failure while a group was still
``deploying`` (a several-minute image pull) fenced the frame with ``rate_unknown`` (e-03). The
ADR 0204 tolerance now also covers a bound frame before first running, under exactly the same
bound: the last GOOD rate observation must be within RATE_STALE_WINDOW_SECONDS, a tolerated read
never moves ``rate_at``, and everything else still fails closed. Fakes only.
"""

import pytest

pytest.importorskip("cryptography")
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from test_salad_safety_service import GROUP, Provider, make_service, reservation  # noqa: E402

from tessera_control.salad_safety_service import RATE_STALE_WINDOW_SECONDS  # noqa: E402

OUTAGE = 10**6


@pytest.fixture
def deploying(tmp_path):
    """A bound frame whose group is deploying (never seen running), 300 s route."""
    tmp_path.chmod(0o700)
    clock = [100.0]
    provider = Provider()
    s = make_service(tmp_path, lambda: clock[0], ec.generate_private_key(ec.SECP256R1()), provider)
    s.retry_sleep = lambda _: None
    body = reservation(seconds=300)
    s.loop()
    s.admin(body)
    s.admin(
        dict(
            operation="bind", reservation=body["reservation"], provider_id=GROUP, allocation_id=None
        )
    )
    provider.state, provider.instance_state = "deploying", "creating"
    yield s, body, clock, provider
    s.close()


def _row(s, b):
    return s._row(b["reservation"])


def _beat(s, b, clock, seconds=5):
    clock[0] += seconds
    s.loop()
    try:
        s.admin(dict(operation="heartbeat", reservation=b["reservation"]))
    except ValueError as error:
        return str(error)
    return None


def test_one_failed_rate_read_while_deploying_does_not_fence(deploying):
    s, b, clock, provider = deploying
    provider.rate_failures = 1  # one transient blip, then the price endpoint answers again
    assert _beat(s, b, clock) is None
    assert _beat(s, b, clock) is None
    row = _row(s, b)
    assert row["first_running_at"] is None
    assert not row["budget_fenced"] and not row["rate_unknown"] and not row["recovery"]
    assert 0 <= clock[0] - row["rate_at"] <= 5  # a fresh read ended the stale stretch
    assert "stop" not in provider.calls
    assert s.guardian.status(b["proposal"]["operation_id"])["status"] == "armed"


def test_deploying_outage_fences_once_the_last_good_rate_is_older_than_the_window(deploying):
    s, b, clock, provider = deploying
    last_good = _row(s, b)["rate_at"]
    provider.rate_failures = OUTAGE
    tolerated = 0
    while clock[0] + 5 - last_good < RATE_STALE_WINDOW_SECONDS:
        assert _beat(s, b, clock) is None
        tolerated += 1
        assert _row(s, b)["rate_at"] == last_good
    assert tolerated >= 1
    assert _beat(s, b, clock) in {"rate_unknown", "stop_only"}
    row = _row(s, b)
    assert row["budget_fenced"] and row["rate_unknown"] and row["recovery"]
    assert clock[0] - last_good >= RATE_STALE_WINDOW_SECONDS


def test_deterministic_rate_failure_while_deploying_still_fences_at_once(deploying):
    s, b, clock, provider = deploying
    provider.rate_age = 6  # a stale observation is not a transient read failure
    clock[0] += 5
    s.loop()
    row = _row(s, b)
    assert row["budget_fenced"] and row["rate_unknown"]


def test_no_tolerance_without_a_good_rate_ever_observed(deploying):
    s, b, clock, provider = deploying
    with s.db:
        s.db.execute(
            "UPDATE reservations SET rate=NULL, rate_at=NULL WHERE reservation=?",
            (b["reservation"],),
        )
    provider.rate_failures = OUTAGE
    assert _beat(s, b, clock) in {"rate_unknown", "stop_only"}
    assert _row(s, b)["budget_fenced"]


def test_an_unbound_reservation_still_fails_closed(tmp_path):
    """No recorded group: nothing to keep alive, the heartbeat refuses on the first failure."""
    tmp_path.chmod(0o700)
    clock = [100.0]
    provider = Provider()
    s = make_service(tmp_path, lambda: clock[0], ec.generate_private_key(ec.SECP256R1()), provider)
    s.retry_sleep = lambda _: None
    try:
        body = reservation(seconds=300)
        s.loop()
        s.admin(body)
        provider.rate_failures = OUTAGE
        clock[0] += 10  # past the shared price read's reuse window
        with pytest.raises(ValueError, match="rate_unknown"):
            s.admin(dict(operation="heartbeat", reservation=body["reservation"]))
        assert s._row(body["reservation"])["budget_fenced"]
    finally:
        s.close()


def test_ready_stays_strict_before_running(deploying):
    """S5: ``ready`` (the create/start admission) is never tolerated: a transient rate-read
    failure inside the window still fences the deploying frame."""
    s, b, clock, provider = deploying
    provider.rate_failures = OUTAGE
    assert _beat(s, b, clock) is None  # a heartbeat inside the window is tolerated
    assert not _row(s, b)["budget_fenced"]
    with pytest.raises(ValueError, match="rate_unknown"):
        s.admin(dict(operation="ready", reservation=b["reservation"]))
    row = _row(s, b)
    assert row["budget_fenced"] and row["recovery"]


def test_a_budget_fenced_frame_fails_closed_before_running(deploying):
    """S5: a budget fence is never tolerated, even inside the window."""
    s, b, clock, provider = deploying
    with s.db:
        s.db.execute(
            "UPDATE reservations SET budget_fenced=1 WHERE reservation=?", (b["reservation"],)
        )
    provider.rate_failures = OUTAGE
    assert _beat(s, b, clock) is not None
    row = _row(s, b)
    assert row["budget_fenced"] and row["recovery"]


def test_a_price_change_after_the_outage_fences(deploying):
    """S5: the tolerated stretch runs on the last good rate; the first good read after it that
    shows another price fences the frame."""
    s, b, clock, provider = deploying
    last_good = _row(s, b)["rate_at"]
    provider.rate_failures = OUTAGE
    assert _beat(s, b, clock) is None
    assert _row(s, b)["rate_at"] == last_good and not _row(s, b)["budget_fenced"]
    provider.rate_failures, provider.rate = 0, "0.2"
    assert _beat(s, b, clock) in {"exposure_fenced", "stop_only"}
    row = _row(s, b)
    assert row["budget_fenced"] and row["rate_unknown"] and row["recovery"]
