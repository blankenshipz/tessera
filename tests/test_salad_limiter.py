"""SaladLimiter (v0.150.0 lane 5): pure, fake clock."""

import threading

import pytest

from tessera_control.salad_limiter import (
    RESERVED,
    SaladLimiter,
    validate_requests_per_minute,
)


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def _send_while_admitted(limiter, clock, cls, step, until):
    sent = []
    while clock.now < until:
        if limiter.admit(cls):
            limiter.note_send(cls)
            sent.append(clock.now)
        clock.now += step
    return sent


def _max_in(sent, seconds):
    best = 0
    for i, start in enumerate(sent):
        best = max(best, sum(1 for t in sent[i:] if t < start + seconds))
    return best


def test_never_more_than_the_limit_in_any_sixty_seconds():
    clock = Clock()
    limiter = SaladLimiter(150, clock=clock)
    sent = _send_while_admitted(limiter, clock, "P1", 0.05, clock.now + 300)
    assert sent
    assert _max_in(sent, 60) <= 150


def test_never_more_than_a_quarter_in_any_ten_seconds():
    clock = Clock()
    limiter = SaladLimiter(200, clock=clock)
    sent = _send_while_admitted(limiter, clock, "P1", 0.01, clock.now + 120)
    assert _max_in(sent, 10) <= 200 // 4


def test_each_class_stops_at_its_own_threshold():
    clock = Clock()
    limiter = SaladLimiter(220, clock=clock)
    count = 0
    # Fill the 60 s window slowly so the 10 s burst bound never binds.
    for cls, reserve in (("P3", RESERVED["P3"]), ("P2", RESERVED["P2"]), ("P1", RESERVED["P1"])):
        while limiter.admit(cls):
            limiter.note_send(cls)
            count += 1
            clock.now += 0.25
        assert count == 220 - reserve
        assert not limiter.admit(cls)
    assert not limiter.admit("P1")
    assert limiter.admit("P0")


def test_p0_is_admitted_with_a_full_window_an_open_breaker_and_a_penalty():
    clock = Clock()
    limiter = SaladLimiter(60, clock=clock)
    for _ in range(40):
        limiter.note_send("P0")
    for _ in range(5):
        limiter.note_result("5xx")
    limiter.note_result("429", 30)
    stats = limiter.stats()
    assert stats["in_window_60s"] == 40 and stats["opened_total"] == 1
    assert stats["penalty_until_monotonic"] is not None
    for cls in ("P1", "P2", "P3"):
        assert not limiter.admit(cls)
    assert limiter.admit("P0") and limiter.admit("P0", 10)


def test_a_429_honours_retry_after_capped_at_sixty():
    clock = Clock()
    limiter = SaladLimiter(150, clock=clock)
    limiter.note_result("429", 12)
    assert limiter.stats()["penalty_until_monotonic"] == clock.now + 12
    assert not limiter.admit("P2") and not limiter.admit("P3")
    assert limiter.admit("P1")
    limiter.note_send("P1")
    clock.now += 1
    assert not limiter.admit("P1")  # one per 2 s during the penalty
    clock.now += 1
    assert limiter.admit("P1")
    clock.now += 10
    assert limiter.admit("P2")
    limiter.note_result("429", 3600)
    assert limiter.stats()["penalty_until_monotonic"] == clock.now + 60


def test_a_429_without_retry_after_backs_off_with_jitter_and_halves_the_limit():
    for jitter, expected in ((0.0, (1, 2, 4, 8, 15, 15)), (1.0, (2, 4, 8, 16, 30, 30))):
        clock = Clock()
        limiter = SaladLimiter(220, clock=clock, rng=lambda j=jitter: j)
        waits, limits = [], []
        for _ in expected:
            limiter.note_result("429")
            waits.append(limiter.stats()["penalty_until_monotonic"] - clock.now)
            limits.append(limiter.stats()["effective_limit"])
            clock.now += 0.5  # inside the penalty, so each starts from now
        assert tuple(waits) == pytest.approx(expected)
        assert limits[0] == 110 and limits[-1] == 60  # halved, floor 60
    clock.now += 60
    limiter.note_result("2xx")
    limiter.note_result("429")
    # The streak was reset.
    assert limiter.stats()["penalty_until_monotonic"] - clock.now == pytest.approx(2)


def test_the_limit_recovers_ten_a_minute_after_clean_minutes():
    clock = Clock()
    limiter = SaladLimiter(150, clock=clock)
    limiter.note_result("429", 1)
    assert limiter.stats()["effective_limit"] == 75
    clock.now += 59
    assert limiter.stats()["effective_limit"] == 75
    clock.now += 1
    assert limiter.stats()["effective_limit"] == 85
    clock.now += 30
    limiter.note_result("429", 1)  # a 429 halves again and restarts the clean minute
    assert limiter.stats()["effective_limit"] == 60
    clock.now += 59
    assert limiter.stats()["effective_limit"] == 60
    clock.now += 61 * 10
    assert limiter.stats()["effective_limit"] == 150


def test_breaker_opens_on_five_failures_probes_and_closes_on_two_successes():
    clock = Clock()
    limiter = SaladLimiter(150, clock=clock)
    for outcome in ("5xx", "timeout", "connect", "reset"):
        limiter.note_result(outcome)
    assert limiter.stats()["state"] == "closed"
    limiter.note_result("5xx")
    assert limiter.stats()["state"] == "open"
    assert not limiter.admit("P2") and not limiter.admit("P3")
    assert limiter.admit("P1")
    limiter.note_send("P1")
    assert not limiter.admit("P1")  # one per second
    clock.now += 1
    assert limiter.admit("P1")
    clock.now += 4
    assert limiter.admit("P2")  # the probe, 5 s after opening
    limiter.note_send("P2")
    assert not limiter.admit("P2")
    clock.now += 9.9
    assert not limiter.admit("P2")
    clock.now += 0.1
    assert limiter.admit("P2")  # doubled to 10 s
    limiter.note_send("P2")
    limiter.note_result("2xx")
    assert limiter.stats()["state"] == "open"
    limiter.note_result("2xx")
    assert limiter.stats()["state"] == "closed"
    assert limiter.admit("P3")
    # Half of ten or more within 30 s also opens it.
    for i in range(10):
        limiter.note_result("5xx" if i % 2 else "2xx")
    assert limiter.stats()["state"] == "open" and limiter.stats()["opened_total"] == 2


def test_notes_from_two_threads_are_counted_once_each():
    clock = Clock()
    limiter = SaladLimiter(220, clock=clock)

    def worker():
        for _ in range(500):
            limiter.note_send("P0")
            limiter.note_result("2xx")

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert limiter.stats()["in_window_60s"] == 1000


def test_the_lowest_setting_leaves_room_for_polls_and_background_reads():
    """Review N3: at the floor (60) an empty window still admits a poll and a background read."""
    assert validate_requests_per_minute(60) == 60
    limiter = SaladLimiter(60, clock=Clock())
    assert limiter.admit("P2") and limiter.admit("P3")
    limiter.note_result("429", 0)  # the penalty's floor is the same 60: room is never zero
    assert limiter.stats()["effective_limit"] == 60


def test_the_setting_bounds():
    assert validate_requests_per_minute(150) == 150
    for bad in (30, 59, 221, True, 150.0, None, "150"):
        with pytest.raises(ValueError, match="^invalid_salad_requests_per_minute$"):
            validate_requests_per_minute(bad)
