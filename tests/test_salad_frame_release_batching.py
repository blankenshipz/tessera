"""The frame-release sweep writes its receipts in short batches, never across a guardian call.

The first sweep after a deploy walks every historical settled attempt; one write transaction per
ask made a burst of control write contention. Receipts are now kept in memory while the guardian
is asked and written ``RECEIPT_BATCH`` at a time, with a pause between batches. Synthetic only.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime

import pytest

pytest.importorskip("cryptography")
from salad_campaign_fixture import SaladWorld
from test_salad_frame_release_sweep import Guardian, add_attempt, receipts, stamp

from tessera_control import salad_frame_release as sweep


@pytest.fixture
def world(tmp_path):
    world = SaladWorld(tmp_path)
    world.to_awaiting_review()
    world.runner.now = lambda: datetime(2026, 1, 1, tzinfo=UTC)
    return world


class Spy:
    """Records, per runner connection opened, how many receipts it wrote and whether a
    guardian call happened while it was open."""

    def __init__(self, world, guardian):
        self.opened = 0
        self.calls_while_open = 0
        self.open = False
        real = world.runner.connection
        store = world.runner.store
        real_record = store.record_runner_event
        self.written = []

        @contextmanager
        def connection():
            self.opened += 1
            self.open = True
            self.written.append(0)
            try:
                with real() as c:
                    yield c
            finally:
                self.open = False

        def record(*args, **kwargs):
            self.written[-1] += 1
            return real_record(*args, **kwargs)

        world.runner.connection = connection
        store.record_runner_event = record
        real_release = guardian.release

        def release(*args):
            self.calls_while_open += self.open
            return real_release(*args)

        guardian.release = release


def seed(world, count):
    for n in range(count):
        add_attempt(world, n, "settled", stamp(n))


def test_receipts_are_batched_and_no_transaction_spans_a_guardian_call(world):
    seed(world, 20)
    guardian = Guardian()
    spy = Spy(world, guardian)
    pauses = []
    written = sweep.release_settled_frames(world.runner, guardian, sleep=pauses.append)
    assert written == 20 == len(receipts(world))
    assert spy.written == [sweep.RECEIPT_BATCH, sweep.RECEIPT_BATCH]
    assert spy.calls_while_open == 0
    assert pauses == [sweep.BATCH_PAUSE_SECONDS]  # one yield between the two batches


def test_a_short_sweep_is_one_transaction_and_never_pauses(world):
    seed(world, 3)
    guardian = Guardian()
    spy = Spy(world, guardian)
    pauses = []
    assert sweep.release_settled_frames(world.runner, guardian, sleep=pauses.append) == 3
    assert spy.opened == 1 and pauses == []


def test_nothing_asked_opens_no_transaction(world):
    guardian = Guardian()
    spy = Spy(world, guardian)
    assert sweep.release_settled_frames(world.runner, guardian) == 0
    assert spy.opened == 0


def test_a_failed_batch_is_unreceipted_and_asked_again_while_the_next_batch_is_kept(
    world, monkeypatch
):
    seed(world, 15)
    guardian = Guardian()
    real = sweep._receipt_batch
    calls = []

    def flaky(runner, entries, now):
        calls.append(len(entries))
        if len(calls) == 1:
            raise RuntimeError("database is locked")
        return real(runner, entries, now)

    monkeypatch.setattr(sweep, "_receipt_batch", flaky)
    assert sweep.release_settled_frames(world.runner, guardian, sleep=lambda _: None) == 5
    assert calls == [10, 5] and len(receipts(world)) == 5
    # The ten unreceipted attempts are due again, newest first; the five receipted are done.
    monkeypatch.setattr(sweep, "_receipt_batch", real)
    guardian.asked.clear()
    assert sweep.release_settled_frames(world.runner, guardian, sleep=lambda _: None) == 10
    assert len(guardian.asked) == 10 and len(receipts(world)) == 15
    assert len({r["attempt_id"] for r in receipts(world)}) == 15


def test_lease_loss_in_a_later_batch_keeps_the_earlier_batch_and_drops_the_rest(world):
    from tessera_control.campaign_runner import _LeaseLost

    seed(world, 14)
    guardian = Guardian()
    inner = guardian.release

    def release(reservation, kind, reason):
        if len(guardian.asked) >= 12:
            raise _LeaseLost()
        return inner(reservation, kind, reason)

    guardian.release = release
    with pytest.raises(_LeaseLost):
        sweep.release_settled_frames(world.runner, guardian, sleep=lambda _: None)
    assert len(receipts(world)) == sweep.RECEIPT_BATCH


def test_receipts_keep_their_fields_and_backoff_when_batched(world):
    frames = [add_attempt(world, n, "settled", stamp(n)) for n in range(12)]
    guardian = Guardian({frames[0]: "unavailable", frames[1]: "reservation_missing"})
    sweep.release_settled_frames(world.runner, guardian, sleep=lambda _: None)
    found = {r["attempt_id"]: r for r in receipts(world)}
    assert len(found) == 12
    assert found["att_0"]["outcome"] == "unavailable" and found["att_0"]["final"] is False
    assert found["att_0"]["not_before"] and found["att_0"]["tries"] == 1
    assert found["att_1"]["final"] is True and found["att_1"]["code"] == "reservation_missing"
    assert all(found[f"att_{n}"]["outcome"] == "released" for n in range(2, 12))
    # Refused/receipted attempts back off or finish: the next sweep asks nobody.
    guardian.asked.clear()
    assert sweep.release_settled_frames(world.runner, guardian, sleep=lambda _: None) == 0
