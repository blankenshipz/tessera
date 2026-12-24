"""P2-D: an unreachable guardian is asked for a bounded time, not forever.

The same doubles and real schema as test_salad_frame_release_sweep.py. Synthetic only."""

from __future__ import annotations

from datetime import timedelta

import pytest
from test_salad_frame_release_sweep import (  # noqa: F401
    Guardian,
    add_attempt,
    receipts,
    stamp,
    world,
)

from tessera_control import salad_frame_release as sweep

HOUR = timedelta(seconds=sweep.BACKOFF_MAX_SECONDS)
WINDOW = timedelta(seconds=sweep.UNAVAILABLE_MAX_AGE_SECONDS)


def _ask(world, guardian, count, step=HOUR):  # noqa: F811
    for _ in range(count):
        sweep.release_settled_frames(world.runner, guardian)
        world.clock[0] += step


def test_an_unreachable_guardian_is_asked_inside_the_window_and_not_past_it(world):  # noqa: F811
    frame = add_attempt(world, 1, "settled", stamp(1))
    guardian = Guardian({frame: "unavailable"})
    started = world.clock[0]
    _ask(world, guardian, int(WINDOW / HOUR))  # the last ask is one hour short of the window
    found = receipts(world)
    assert len(found) == len(guardian.asked) == int(WINDOW / HOUR)
    assert not any(r["final"] for r in found) and {r["answered"] for r in found} == {0}
    # The run is dated by its first ask; that first receipt itself carries no new field.
    assert "unavailable_since" not in found[0]
    assert {r["unavailable_since"] for r in found[1:]} == {started.isoformat()}

    assert world.clock[0] - started == WINDOW
    _ask(world, guardian, 5)
    found = receipts(world)
    assert len(guardian.asked) == len(found) == int(WINDOW / HOUR) + 1
    assert found[-1]["final"] is True and found[-1]["not_before"] is None
    assert found[-1]["outcome"] == "unavailable"


@pytest.mark.parametrize("answer", ["requested", "guardian_loop_unready"])
def test_an_answer_ends_the_run_and_the_window_starts_again(world, answer):  # noqa: F811
    frame = add_attempt(world, 1, "settled", stamp(1))
    guardian = Guardian({frame: "unavailable"})
    _ask(world, guardian, int(WINDOW / HOUR) - 1)
    guardian.answers[frame] = answer
    _ask(world, guardian, 1)
    assert "unavailable_since" not in receipts(world)[-1]
    guardian.answers[frame] = "unavailable"
    _ask(world, guardian, 20)
    assert receipts(world)[-1]["final"] is False


def test_answered_asks_still_stop_at_max_tries(world):  # noqa: F811
    frame = add_attempt(world, 1, "settled", stamp(1))
    guardian = Guardian({frame: "requested"})
    _ask(world, guardian, sweep.MAX_TRIES + 3)
    found = receipts(world)
    assert len(guardian.asked) == len(found) == sweep.MAX_TRIES
    assert [r["final"] for r in found] == [False] * (sweep.MAX_TRIES - 1) + [True]
    assert not any("unavailable_since" in r for r in found)


def test_a_long_control_outage_does_not_give_up_after_two_asks(world):  # noqa: F811
    frame = add_attempt(world, 1, "settled", stamp(1))
    guardian = Guardian({frame: "unavailable"})
    _ask(world, guardian, 1, step=WINDOW * 2)  # no sweep ran for two weeks
    _ask(world, guardian, sweep.MAX_TRIES - 2)
    assert not any(r["final"] for r in receipts(world))
    _ask(world, guardian, 1)
    assert receipts(world)[-1]["final"] is True


def test_a_receipt_from_before_the_field_dates_its_run():
    old = {"outcome": "unavailable", "tries": 3, "not_before": "2026-01-01T00:04:00+00:00"}
    assert sweep._unavailable_since(old) == "2026-01-01T00:00:00+00:00"
    for other in (None, dict(old, outcome="requested"), dict(old, not_before=None)):
        assert sweep._unavailable_since(other) is None


def test_only_the_asks_of_the_current_run_count_towards_giving_up(world):  # noqa: F811
    frame = add_attempt(world, 1, "settled", stamp(1))
    guardian = Guardian({frame: "unavailable"})
    _ask(world, guardian, sweep.MAX_TRIES + 2)  # an earlier outage
    assert receipts(world)[-1]["unavailable_asks"] == sweep.MAX_TRIES + 2
    guardian.answers[frame] = "requested"
    _ask(world, guardian, 1)
    assert "unavailable_asks" not in receipts(world)[-1]
    guardian.answers[frame] = "unavailable"
    _ask(world, guardian, 1, step=WINDOW * 2)  # one ask, then no sweep ran for two weeks
    _ask(world, guardian, sweep.MAX_TRIES - 2)
    assert receipts(world)[-1]["final"] is False
    _ask(world, guardian, 1)
    assert receipts(world)[-1]["final"] is True


def test_a_time_without_a_zone_is_read_as_utc():
    dated = {"outcome": "unavailable", "unavailable_since": "2026-01-01T00:00:00"}
    undated = {"outcome": "unavailable", "tries": 3, "not_before": "2026-01-01T00:04:00"}
    now = sweep.datetime(2026, 1, 9, tzinfo=sweep.UTC)
    for receipt in (dated, undated):
        since = sweep._unavailable_since(receipt)
        assert since == "2026-01-01T00:00:00+00:00"
        assert sweep._given_up(sweep.MAX_TRIES, since, now) is True
    assert sweep._unavailable_asks(dated) == 1
    assert sweep._unavailable_asks(dict(dated, unavailable_asks="x")) == 1
