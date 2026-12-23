"""Control's settle sweep asks the guardian to close settled attempts' frames, on the real schema.

A real campaign store and runner (``SaladWorld``); the guardian is a test double with ``read`` and
``release``. Extra settled attempts are cloned from the campaign's own attempt rows. The sweep
never releases anything itself: it asks, receipts the answer, and stops asking once an answer is
terminal (released, already closed, a final refusal or the retry cap). Synthetic only.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("cryptography")
from salad_campaign_fixture import SaladWorld

from tessera_control import salad_frame_release as sweep
from tessera_control.store import _connect, canonical_digest


class Guardian:
    """Answers per reservation: a refusal code, ``unavailable``, ``requested`` or ``released``."""

    def __init__(self, answers=None, default="released", on_call=None):
        self.answers, self.default, self.on_call = dict(answers or {}), default, on_call
        self.asked: list[tuple[str, str]] = []

    def read(self, reservation):
        return None if self.answers.get(reservation) == "unreachable" else {"verdict": "open"}

    def release(self, reservation, kind, reason):
        self.asked.append((reservation, kind))
        if self.on_call is not None:
            self.on_call()
        answer = self.answers.get(reservation, self.default)
        if answer in {"released", "requested", "unavailable"}:
            return {"outcome": answer, "code": None}
        if answer == "unreachable":
            return {"outcome": "unavailable", "code": None}
        return {"outcome": "refused", "code": answer}


@pytest.fixture
def world(tmp_path):
    world = SaladWorld(tmp_path)
    world.to_awaiting_review()
    clock = [datetime(2026, 1, 1, tzinfo=UTC)]
    world.runner.now = lambda: clock[0]
    world.clock = clock
    return world


def _insert(connection, table, row):
    names = ",".join(row)
    marks = ",".join("?" for _ in row)
    connection.execute(f"INSERT INTO {table}({names}) VALUES({marks})", tuple(row.values()))  # noqa: S608


def add_attempt(world, n, phase, updated_at):
    """A settled/unclaimed Salad attempt cloned from the campaign's own rows (own stage key)."""
    base = world.attempt()
    key = f"s{n}"
    with _connect(world.env.state / "tessera.sqlite3") as connection:
        stage = dict(
            connection.execute(
                "SELECT * FROM campaign_stages WHERE campaign_id=? AND stage_key=?",
                (base["campaign_id"], base["stage_key"]),
            ).fetchone()
        )
        stage["stage_key"] = key
        _insert(connection, "campaign_stages", stage)
        attempt = dict(base)
        attempt.update(id=f"att_{n}", stage_key=key, grant_id=None, settled_cents=0)
        _insert(connection, "campaign_stage_attempts", attempt)
        salad = dict(
            connection.execute(
                "SELECT * FROM campaign_salad_attempts WHERE attempt_id=?", (base["id"],)
            ).fetchone()
        )
        salad.update(
            attempt_id=f"att_{n}",
            phase=phase,
            route_id=f"route_{n}",
            proposal_digest="d" * 64,
            updated_at=updated_at,
        )
        _insert(connection, "campaign_salad_attempts", salad)
    return canonical_digest([f"route_{n}", "d" * 64])


def receipts(world, attempt_id=None):
    found = world.events(sweep.EVENT)
    return [r for r in found if attempt_id is None or r["attempt_id"] == attempt_id]


def stamp(minute):
    return (datetime(2025, 12, 1, tzinfo=UTC) + timedelta(minutes=minute)).isoformat()


REFUSALS = [
    "close_frame_not_applicable",
    "reservation_missing",
    "release_unclaimed_not_applicable",
    "reconcile_not_applicable",
]


def test_refused_attempts_never_hold_the_slots_of_a_newly_settled_never_ready_attempt(world):
    answers = {}
    for n in range(25):  # more than one sweep's worth, all older than the new attempt
        frame = add_attempt(world, n, "settled" if n % 2 else "unclaimed", stamp(n))
        answers[frame] = REFUSALS[n % len(REFUSALS)]
    guardian = Guardian(answers)
    sweep.release_settled_frames(world.runner, guardian)
    first = len(guardian.asked)
    assert first == sweep.SWEEP_LIMIT
    # A never-ready attempt is settled unclaimed after the refused ones: asked in the next sweep.
    new = add_attempt(world, 99, "unclaimed", stamp(1000))
    sweep.release_settled_frames(world.runner, guardian)
    assert guardian.asked[first] == (new, "unclaimed")
    (receipt,) = receipts(world, "att_99")
    assert receipt["outcome"] == "released" and receipt["settlement_cents"] == 0
    # Every refusal is a final receipt, written once; the next sweeps ask nobody.
    for n in range(25):
        (refused,) = receipts(world, f"att_{n}")
        assert refused["outcome"] == "refused" and refused["final"] is True
        assert refused["code"] == REFUSALS[n % len(REFUSALS)]
    asked = len(guardian.asked)
    world.clock[0] += timedelta(days=2)
    assert sweep.release_settled_frames(world.runner, guardian) == 0
    assert len(guardian.asked) == asked == 26


def test_newest_first_within_a_single_sweep(world):
    for n in range(sweep.SWEEP_LIMIT + 3):
        add_attempt(world, n, "settled", stamp(n))
    new = add_attempt(world, 99, "unclaimed", stamp(1000))
    guardian = Guardian(default="reservation_missing")
    guardian.answers[new] = "released"
    sweep.release_settled_frames(world.runner, guardian)
    assert guardian.asked[0] == (new, "unclaimed")
    assert receipts(world, "att_99")[0]["outcome"] == "released"


def test_a_transient_answer_is_retried_after_its_backoff_not_every_sweep(world):
    frame = add_attempt(world, 1, "settled", stamp(1))
    guardian = Guardian({frame: "unavailable"})
    sweep.release_settled_frames(world.runner, guardian)
    (first,) = receipts(world)
    assert first["outcome"] == "unavailable" and first["final"] is False
    assert first["tries"] == 1 and first["not_before"] is not None
    sweep.release_settled_frames(world.runner, guardian)  # inside the backoff: not asked
    assert len(guardian.asked) == 1
    world.clock[0] += timedelta(seconds=sweep.BACKOFF_BASE_SECONDS)
    guardian.answers[frame] = "released"
    sweep.release_settled_frames(world.runner, guardian)
    assert len(guardian.asked) == 2
    assert [r["outcome"] for r in receipts(world)] == ["unavailable", "released"]
    world.clock[0] += timedelta(days=1)
    sweep.release_settled_frames(world.runner, guardian)
    assert len(guardian.asked) == 2  # released: never asked again


def test_a_frame_that_never_closes_is_asked_at_most_max_tries_times(world):
    frame = add_attempt(world, 1, "settled", stamp(1))
    guardian = Guardian({frame: "requested"})
    for _ in range(sweep.MAX_TRIES + 3):
        world.clock[0] += timedelta(seconds=sweep.BACKOFF_MAX_SECONDS)
        sweep.release_settled_frames(world.runner, guardian)
    assert len(guardian.asked) == sweep.MAX_TRIES
    found = receipts(world)
    assert [r["tries"] for r in found] == list(range(1, sweep.MAX_TRIES + 1))
    assert found[-1]["final"] is True and not any(r["final"] for r in found[:-1])


def test_a_refusal_without_a_final_code_is_retried(world):
    frame = add_attempt(world, 1, "unclaimed", stamp(1))
    guardian = Guardian({frame: "guardian_loop_unready"})
    sweep.release_settled_frames(world.runner, guardian)
    (first,) = receipts(world)
    assert (first["outcome"], first["code"], first["final"]) == (
        "refused",
        "guardian_loop_unready",
        False,
    )
    world.clock[0] += timedelta(seconds=sweep.BACKOFF_BASE_SECONDS)
    sweep.release_settled_frames(world.runner, guardian)
    assert len(guardian.asked) == 2


def test_the_per_sweep_time_budget_stops_asking(world):
    for n in range(5):
        add_attempt(world, n, "settled", stamp(n))
    ticks = [0.0]

    def slow_call():
        ticks[0] += 10.0  # each guardian call takes ten seconds

    guardian = Guardian(default="released", on_call=slow_call)
    written = sweep.release_settled_frames(
        world.runner, guardian, budget_seconds=25.0, monotonic=lambda: ticks[0]
    )
    assert written == len(guardian.asked) == 3
    # The rest are asked by the next sweep, newest first.
    sweep.release_settled_frames(
        world.runner, guardian, budget_seconds=25.0, monotonic=lambda: ticks[0]
    )
    assert len(guardian.asked) == 5 and len(receipts(world)) == 5


def test_receipts_are_read_incrementally_and_a_fresh_runner_rebuilds_them(world):
    from tessera_control.campaign_runner import CampaignRunner

    frame = add_attempt(world, 1, "settled", stamp(1))
    guardian = Guardian({frame: "close_frame_not_applicable"})
    sweep.release_settled_frames(world.runner, guardian)
    # The receipt written by this sweep is read by the next one (events after the cursor).
    sweep.release_settled_frames(world.runner, guardian)
    cache = world.runner.provider_state[sweep._STATE_KEY]
    assert cache["latest"]["att_1"]["final"] is True and cache["cursor"] > 0
    assert len(guardian.asked) == 1
    # A restarted runner (empty scratch space) reads the durable receipts: not asked again.
    restarted = CampaignRunner(world.env.state)
    restarted.now = world.runner.now
    sweep.release_settled_frames(restarted, guardian)
    assert len(guardian.asked) == 1


def test_an_open_attempt_is_never_asked_and_no_reader_asks_nothing(world):
    add_attempt(world, 1, "executing", stamp(1))
    guardian = Guardian()
    assert sweep.release_settled_frames(world.runner, guardian) == 0
    assert sweep.release_settled_frames(world.runner, None) == 0
    assert guardian.asked == [] and receipts(world) == []


def test_an_already_closed_frame_is_receipted_without_a_release_request(world):
    add_attempt(world, 1, "settled", stamp(1))

    class Closed(Guardian):
        def read(self, reservation):
            return {"verdict": "stopped"}

    guardian = Closed()
    sweep.release_settled_frames(world.runner, guardian)
    assert guardian.asked == []
    (receipt,) = receipts(world)
    assert receipt["outcome"] == "already_closed" and receipt["request"] == "close"


def test_receipts_carry_closed_fields_only(world):
    add_attempt(world, 1, "settled", stamp(1))

    class Down(Guardian):
        def release(self, reservation, kind, reason):
            raise OSError("secret-host-detail")

    sweep.release_settled_frames(world.runner, Down())
    (receipt,) = receipts(world)
    assert receipt["outcome"] == "unavailable" and receipt["code"] is None
    assert "secret-host-detail" not in json.dumps(receipts(world))
    assert set(receipt) == {
        "campaign_id",
        "attempt_id",
        "frame_id",
        "route_id",
        "reason",
        "request",
        "outcome",
        "code",
        "tries",
        "answered",
        "not_before",
        "final",
        "settlement_cents",
        "operational_only",
    }


def test_lease_loss_propagates_and_writes_no_receipt(world):
    from tessera_control.campaign_runner import _LeaseLost

    add_attempt(world, 1, "settled", stamp(1))

    class Lost(Guardian):
        def release(self, reservation, kind, reason):
            raise _LeaseLost()

    with pytest.raises(_LeaseLost):
        sweep.release_settled_frames(world.runner, Lost())
    assert receipts(world) == []


def test_reader_set_routes_release_to_the_owner_only():
    from tessera_control.guardian_record_reader import GuardianReaderSet

    class One:
        def __init__(self, label, held):
            self.label, self.held, self.calls = label, held, []

        def holds(self, reservation):
            return self.held, self.label

        def release(self, reservation, kind, reason):
            self.calls.append((reservation, kind, reason))
            return {"outcome": "released", "code": None}

    frame = "a" * 64
    first, second = One("one", False), One("two", True)
    readers = GuardianReaderSet([first, second])
    assert readers.release(frame, "close", "r") == {"outcome": "released", "code": None}
    assert first.calls == [] and second.calls == [(frame, "close", "r")]
    nobody = GuardianReaderSet([One("one", False), One("two", False)])
    assert nobody.release(frame, "close", "r") == {"outcome": "unavailable", "code": None}


def test_https_reader_release_maps_replies_and_never_raises():
    from tessera_control.guardian_record_reader import HttpsGuardianRecordReader

    class GuardianRefused(Exception):
        def __init__(self, code):
            self.code = code

    class Client:
        def __init__(self, reply):
            self.reply, self.bodies = reply, []

        def _call(self, body):
            self.bodies.append(body)
            if isinstance(self.reply, Exception):
                raise self.reply
            return self.reply

    frame = "b" * 64
    client = Client({"status": "reconciled"})
    reader = HttpsGuardianRecordReader(client)
    assert reader.release(frame, "unclaimed", "auto_unclaimed_close")["outcome"] == "released"
    assert client.bodies[0] == {
        "operation": "release_unclaimed",
        "reservation": frame,
        "proof": {"proof": "no_create_or_start_claim", "reason": "auto_unclaimed_close"},
    }
    client.reply = {"status": "armed"}
    assert reader.release(frame, "close", "x")["outcome"] == "requested"
    assert client.bodies[1] == {"operation": "close_frame", "reservation": frame}
    client.reply = GuardianRefused("close_frame_not_applicable")
    assert reader.release(frame, "close", "x") == {
        "outcome": "refused",
        "code": "close_frame_not_applicable",
    }
    client.reply = OSError("host")
    assert reader.release(frame, "close", "x") == {"outcome": "unavailable", "code": None}
    client.reply = {"status": "weird"}
    assert reader.release(frame, "close", "x")["outcome"] == "unavailable"
    before = len(client.bodies)
    assert reader.release("not-hex", "close", "x")["outcome"] == "unavailable"
    assert len(client.bodies) == before


def test_an_unreachable_guardian_never_abandons_a_frame(world):
    """``unavailable`` is no answer: it backs off but never ends the asking, and it does not use
    up the answers a guardian that comes back may still give."""
    frame = add_attempt(world, 1, "settled", stamp(1))
    guardian = Guardian({frame: "unavailable"})
    for _ in range(sweep.MAX_TRIES + 4):
        world.clock[0] += timedelta(seconds=sweep.BACKOFF_MAX_SECONDS)
        sweep.release_settled_frames(world.runner, guardian)
    found = receipts(world)
    assert len(guardian.asked) == len(found) == sweep.MAX_TRIES + 4
    assert not any(r["final"] for r in found) and {r["answered"] for r in found} == {0}
    guardian.answers[frame] = "requested"
    for _ in range(sweep.MAX_TRIES + 2):
        world.clock[0] += timedelta(seconds=sweep.BACKOFF_MAX_SECONDS)
        sweep.release_settled_frames(world.runner, guardian)
    last = receipts(world)[-1]
    assert last["final"] is True and last["answered"] == sweep.MAX_TRIES
