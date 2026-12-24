"""The launch ledger: what it keeps, what it refuses, and who may read it."""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import stat
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from compute_vendor_payloads import spec

from tessera_control import compute_vendor_cli as cli
from tessera_control import compute_vendor_ledger as ledgers
from tessera_control.campaign_providers import Settlement
from tessera_control.compute_vendor_fixture import ManualClock
from tessera_control.compute_vendor_ledger import LaunchLedger, LedgerError
from tessera_control.compute_vendor_ops import bind_launch

START = datetime(2026, 1, 1, tzinfo=UTC)
GONE = {"cents": 12, "basis": "human_reconcile", "final": False}


def bound(vendor="runpod", reference="attempt", ordinal=0, *, now=START, **changes):
    return bind_launch(vendor, reference, ordinal, spec(**changes), now=now)


@pytest.fixture
def path(tmp_path):
    return tmp_path / "launches.sqlite"


@pytest.fixture
def clock():
    return ManualClock()


@pytest.fixture
def ledger(path, clock):
    with opened(path, clock) as found:
        yield found


def opened(path, clock, **changes):
    return LaunchLedger(path, now=clock.now, sleep=clock.sleep, clock=clock.monotonic, **changes)


def raw(path, statement, *values):
    """Change the file behind the ledger's back."""
    db = sqlite3.connect(path)
    try:
        rows = db.execute(statement, values).fetchall()
        db.commit()
        return rows
    finally:
        db.close()


def mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


# -- what is kept ------------------------------------------------------------------------------


@pytest.mark.parametrize("vendor", ["runpod", "vast", "modal", "lambda"])
def test_a_binding_survives_a_restart_unchanged(path, clock, vendor):
    # Bound in another zone and with microseconds: the binding holds UTC to the second.
    moment = datetime(2026, 3, 1, 1, 2, 3, 456789, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    binding = bound(vendor, "campaign:stage-1.a_b", 1_000_000, now=moment, env={"A": "é"})
    with opened(path, clock) as first:
        first.record_binding(binding)
    with opened(path, clock) as second:
        (entry,) = second.list_open()
    assert entry.binding == binding and entry.binding.to_json() == binding.to_json()
    assert type(entry.binding.launch_ordinal) is int
    assert entry.binding.bound_at == "2026-02-28T19:32:03Z"
    assert entry.binding.deadline == datetime(2026, 2, 28, 20, 47, 3, tzinfo=UTC)
    assert (entry.token, entry.vendor_id) == (binding.token, vendor)
    assert (entry.state, entry.external_id, entry.settlement) == ("bound", None, None)


def test_every_value_of_a_row_survives_a_restart(path, clock):
    binding = bound()
    with opened(path, clock) as first:
        first.record_binding(binding)
        clock.advance(60)
        updated = first.update(
            binding.token,
            "launched",
            "pod1",
            "a" * 64,
            quoted_rate_usd="0.123456789012345678",
            reason="deadline",
        )
    with opened(path, clock) as second:
        assert second.get(binding.token) == updated
    assert Decimal(updated.quoted_rate_usd) == Decimal("0.123456789012345678")
    assert (updated.external_id, updated.receipt_digest) == ("pod1", "a" * 64)
    assert updated.reason == "deadline"
    assert (updated.created_at, updated.updated_at) == (
        "2026-01-01T00:00:00Z",
        "2026-01-01T00:01:00Z",
    )


def test_a_settlement_keeps_decimals_moments_and_nested_values(path, clock):
    binding = bound()
    settlement = {
        "rate": Decimal("0.10"),
        "tiny": Decimal("1E-9"),
        "ended": datetime(2026, 1, 1, 6, 30, tzinfo=timezone(timedelta(hours=1))),
        "cents": None,
        "nested": {"removed": ["pod1", "pod2"], "deep": {"final": False, "count": 2}},
    }
    with opened(path, clock) as first:
        first.record_binding(binding)
        clock.advance(90)
        first.mark_settled(binding.token, settlement)
    with opened(path, clock) as second:
        entry = second.get(binding.token)
    assert entry.settlement == {
        "rate": "0.10",  # as written: neither a float nor without its last digit
        "tiny": "0.000000001",
        "ended": "2026-01-01T05:30:00Z",
        "cents": None,
        "nested": {"removed": ["pod1", "pod2"], "deep": {"final": False, "count": 2}},
    }
    assert (entry.state, entry.settled_at) == ("settled", "2026-01-01T00:01:30Z")


def test_a_campaign_settlement_is_accepted(ledger):
    binding = bound()
    ledger.record_binding(binding)
    entry = ledger.mark_settled(binding.token, Settlement(0, "unclaimed_zero", True))
    assert (entry.settlement["cents"], entry.settlement["final"]) == (0, True)


@pytest.mark.parametrize(
    "damage",
    [
        lambda body: {**body, "deadline_at": "2027-01-01T00:00:00Z", "extra": 1},
        lambda body: {**body, "token": "0" * 32},
        lambda body: {key: value for key, value in body.items() if key != "bound_at"},
        lambda body: [],
    ],
)
def test_a_damaged_binding_is_never_returned(ledger, path, damage):
    bad, good = bound(reference="bad"), bound(reference="good")
    ledger.record_binding(bad)
    ledger.record_binding(good)
    text = json.dumps(damage(bad.to_json()), sort_keys=True, separators=(",", ":"))
    raw(path, "UPDATE launches SET binding=? WHERE token=?", text, bad.token)
    with pytest.raises(LedgerError, match="ledger_binding_corrupt"):
        ledger.get(bad.token)
    with pytest.raises(LedgerError, match="ledger_binding_corrupt"):
        ledger.list_open()
    reported = []
    assert [entry.token for entry in ledger.list_open(on_corrupt=reported.append)] == [good.token]
    assert reported == [bad.token]


# -- recording and updating --------------------------------------------------------------------


def test_recording_the_same_binding_again_changes_nothing(ledger, clock):
    binding = bound()
    first = ledger.record_binding(binding, external_id="pod1", state="launched")
    clock.advance(30)
    assert ledger.record_binding(binding) == first  # nor does the default state take it back
    assert len(ledger.list_all()) == 1


def test_recording_again_fills_in_what_is_new(ledger, clock):
    binding = bound()
    ledger.record_binding(binding)
    clock.advance(30)
    entry = ledger.record_binding(
        binding, external_id="pod1", state="launched", receipt_digest="b" * 64
    )
    assert (entry.state, entry.external_id, entry.receipt_digest) == ("launched", "pod1", "b" * 64)
    assert (entry.created_at, entry.updated_at) == ("2026-01-01T00:00:00Z", "2026-01-01T00:00:30Z")


def test_another_binding_under_the_same_token_is_refused(ledger):
    binding = bound()
    later = bound(now=START + timedelta(hours=1))  # the token does not depend on the time
    assert later.token == binding.token and later != binding
    first = ledger.record_binding(binding)
    for other in (later, replace(binding, attempt_ref="other")):
        with pytest.raises(LedgerError, match="ledger_binding_conflict"):
            ledger.record_binding(other, state="launched", external_id="pod9")
    assert ledger.list_open() == [first]


def test_a_settled_launch_cannot_be_opened_again(ledger):
    binding = bound()
    ledger.record_binding(binding)
    settled = ledger.mark_settled(binding.token, GONE)
    with pytest.raises(LedgerError, match="ledger_already_settled"):
        ledger.record_binding(binding)
    with pytest.raises(LedgerError, match="ledger_already_settled"):
        ledger.update(binding.token, "launched")
    assert ledger.get(binding.token) == settled


def test_an_update_leaves_what_it_does_not_name(ledger):
    binding = bound()
    ledger.record_binding(
        binding, external_id="pod1", receipt_digest="a" * 64, quoted_rate_usd="0.69"
    )
    entry = ledger.update(binding.token, "cleanup_pending", reason="deadline")
    assert (entry.state, entry.reason) == ("cleanup_pending", "deadline")
    assert (entry.external_id, entry.receipt_digest) == ("pod1", "a" * 64)
    assert entry.quoted_rate_usd == "0.69"
    assert ledger.update(binding.token, "cleanup_pending", None, "c" * 64).receipt_digest[0] == "c"


def test_a_known_workload_id_is_never_replaced(ledger):
    binding = bound()
    ledger.record_binding(binding, external_id="pod1")
    ledger.update(binding.token, "launched", "pod1")
    with pytest.raises(LedgerError, match="ledger_external_id_conflict"):
        ledger.update(binding.token, "launched", "pod2")
    assert ledger.get(binding.token).external_id == "pod1"


def test_an_unknown_token_is_refused(ledger):
    assert ledger.get("0" * 32) is None
    with pytest.raises(LedgerError, match="ledger_token_unknown"):
        ledger.update("0" * 32, "launched")
    with pytest.raises(LedgerError, match="ledger_token_unknown"):
        ledger.mark_settled("0" * 32, GONE)


@pytest.mark.parametrize(
    ("values", "code"),
    [
        ({"state": "settled"}, "ledger_state_invalid"),  # only ``mark_settled`` closes a row
        ({"state": "running"}, "ledger_state_invalid"),
        ({"external_id": ""}, "ledger_external_id_invalid"),
        ({"external_id": "a\nb"}, "ledger_external_id_invalid"),
        ({"external_id": "x" * 129}, "ledger_external_id_invalid"),
        ({"receipt_digest": "A" * 64}, "ledger_receipt_digest_invalid"),
        ({"receipt_digest": "a" * 63}, "ledger_receipt_digest_invalid"),
        ({"quoted_rate_usd": "free"}, "ledger_rate_invalid"),
        ({"quoted_rate_usd": 0.69}, "ledger_rate_invalid"),
        ({"reason": "Because of it"}, "ledger_reason_invalid"),
    ],
)
def test_a_value_out_of_shape_writes_nothing(ledger, values, code):
    binding = bound()
    first = ledger.record_binding(binding)
    with pytest.raises(LedgerError, match=code):
        ledger.update(binding.token, **{"state": "launched", **values})
    if "reason" not in values:
        with pytest.raises(LedgerError, match=code):
            ledger.record_binding(bound(reference="second"), **values)
    assert ledger.list_all() == [first]


# -- reading and settling ----------------------------------------------------------------------


def test_open_launches_come_with_the_earliest_deadline_first(ledger):
    late, early, middle, closed = (
        bound(reference=name, now=START + timedelta(hours=hours))
        for name, hours in (("late", 3), ("early", 1), ("middle", 2), ("closed", 0))
    )
    states = {late: "launched", early: "uncertain", middle: "cleanup_pending", closed: "bound"}
    for binding, state in states.items():
        ledger.record_binding(binding, state=state)
    ledger.mark_settled(closed.token, GONE)
    assert [entry.binding for entry in ledger.list_open()] == [early, middle, late]
    assert [entry.binding for entry in ledger.list_all()] == [closed, early, middle, late]


def test_the_first_settlement_stays(ledger, clock):
    binding = bound()
    ledger.record_binding(binding, external_id="pod1")
    first = ledger.mark_settled(binding.token, GONE)
    clock.advance(60)
    assert ledger.mark_settled(binding.token, dict(reversed(GONE.items()))) == first
    with pytest.raises(LedgerError, match="ledger_already_settled"):
        ledger.mark_settled(binding.token, {**GONE, "cents": 0})
    assert ledger.get(binding.token) == first


@pytest.mark.parametrize(
    "settlement",
    [None, {}, "gone", {"cents": float("nan")}, {"x": object()}, {"x": "y" * 65536}],
    ids=["none", "empty", "text", "nan", "object", "large"],
)
def test_an_unusable_settlement_leaves_the_launch_open(ledger, settlement):
    binding = bound()
    ledger.record_binding(binding)
    with pytest.raises(LedgerError, match="ledger_settlement_invalid"):
        ledger.mark_settled(binding.token, settlement)
    assert [entry.token for entry in ledger.list_open()] == [binding.token]


# -- the file ----------------------------------------------------------------------------------


def test_the_schema_version_is_written(ledger, path):
    assert raw(path, "PRAGMA user_version") == [(ledgers.LEDGER_SCHEMA_VERSION,)]


@pytest.mark.parametrize("version", [2, 99, -1, 0])
def test_an_unknown_schema_is_refused_and_not_touched(path, clock, version):
    """Version 0 with tables is some other database, not a new ledger."""
    raw(path, "CREATE TABLE launches (token TEXT)")
    raw(path, f"PRAGMA user_version={version}")
    path.chmod(0o600)
    before = path.read_bytes()
    with pytest.raises(LedgerError, match="ledger_schema_unsupported"):
        opened(path, clock)
    assert path.read_bytes() == before


def test_a_file_that_is_no_database_is_refused_and_not_touched(path, clock):
    path.write_bytes(b"not a database" * 100)
    path.chmod(0o600)
    with pytest.raises(LedgerError, match="ledger_unreadable"):
        opened(path, clock)
    assert path.read_bytes() == b"not a database" * 100


def test_the_files_are_owner_only_whatever_the_umask(path, clock):
    before = os.umask(0)
    try:
        with opened(path, clock) as ledger:
            ledger.record_binding(bound())
    finally:
        os.umask(before)
    names = {item.name for item in path.parent.iterdir()}
    assert names == {"launches.sqlite", "launches.sqlite.lock"}
    assert {mode(path.parent / name) for name in names} == {0o600}


@pytest.mark.parametrize("name", ["launches.sqlite", "launches.sqlite.lock"])
@pytest.mark.parametrize("bits", [0o640, 0o604, 0o620])
def test_a_file_others_may_open_is_refused(path, clock, name, bits):
    opened(path, clock).close()
    (path.parent / name).chmod(bits)
    with pytest.raises(LedgerError, match="ledger_file_not_private"):
        opened(path, clock)


@pytest.mark.parametrize("link", [os.symlink, os.link])
def test_a_linked_file_is_refused(tmp_path, path, clock, link):
    elsewhere = tmp_path / "elsewhere.sqlite"
    opened(elsewhere, clock).close()
    link(elsewhere, path)
    with pytest.raises(LedgerError, match="ledger_file_not_private"):
        opened(path, clock)


def test_the_directory_must_be_absolute_present_and_private(tmp_path, clock):
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o755)
    for path, code in (
        ("launches.sqlite", "ledger_path_not_absolute"),
        (tmp_path / ".." / "launches.sqlite", "ledger_path_not_absolute"),
        (tmp_path / "absent" / "launches.sqlite", "ledger_directory_unavailable"),
        (shared / "launches.sqlite", "ledger_directory_not_private"),
    ):
        with pytest.raises(LedgerError, match=code):
            opened(path, clock)
    assert list(shared.iterdir()) == []


# -- the lock ----------------------------------------------------------------------------------


@pytest.fixture
def held(ledger, path):
    """The lock as another process holds it: ``flock`` belongs to the open file."""
    fd = os.open(f"{path}.lock", os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    yield fd
    os.close(fd)


def test_a_write_waits_for_the_lock_and_then_gives_up(ledger, path, clock, held):
    binding = bound()
    writes = (
        lambda: ledger.record_binding(binding),
        lambda: ledger.update(binding.token, "launched"),
        lambda: ledger.mark_settled(binding.token, GONE),
        lambda: opened(path, clock),
    )
    for write in writes:
        started = clock.elapsed
        with pytest.raises(LedgerError, match="ledger_busy"):
            write()
        waited = clock.elapsed - started
        assert ledgers.LOCK_WAIT_SECONDS <= waited < ledgers.LOCK_WAIT_SECONDS + 1
    assert ledger.list_all() == []  # reading needs no lock
    fcntl.flock(held, fcntl.LOCK_UN)
    assert ledger.record_binding(binding).binding == binding


def test_a_write_goes_on_when_the_lock_is_released(ledger, clock, held):
    sleep = clock.sleep

    def release(seconds):
        sleep(seconds)
        if clock.elapsed >= 1:
            fcntl.flock(held, fcntl.LOCK_UN)

    ledger._sleep = release
    ledger.record_binding(bound())
    assert 1 <= clock.elapsed < 2


def test_the_lock_is_held_for_a_write_only(path, clock):
    seen = []

    def locked():
        fd = os.open(f"{path}.lock", os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        finally:
            os.close(fd)
        return False

    def now():  # asked for in the middle of a write
        seen.append(locked())
        return clock.now()

    with LaunchLedger(path, now=now, sleep=clock.sleep, clock=clock.monotonic) as ledger:
        ledger.record_binding(bound())
        ledger.mark_settled(bound().token, GONE)
        assert seen == [True, True]
        assert not locked()


def test_a_write_that_fails_is_undone_and_releases_the_lock(ledger):
    binding = bound()
    now = ledger._now

    def broken():
        raise RuntimeError("no clock")

    ledger._now = broken
    with pytest.raises(RuntimeError):
        ledger.record_binding(binding)
    ledger._now = now
    assert ledger.list_all() == []
    assert ledger.record_binding(binding).state == "bound"


def test_two_open_ledgers_see_each_other(ledger, path, clock):
    first, second = bound(reference="first"), bound(reference="second")
    with opened(path, clock) as other:
        ledger.record_binding(first)
        other.record_binding(second)
        ledger.mark_settled(second.token, GONE)
        assert [entry.token for entry in other.list_open()] == [first.token]


def test_a_closed_ledger_refuses_to_write(path, clock):
    ledger = opened(path, clock)
    ledger.close()
    ledger.close()
    with pytest.raises(LedgerError, match="ledger_closed"):
        ledger.record_binding(bound())


# -- the operator's view -----------------------------------------------------------------------


def test_the_ledger_command_shows_open_launches(ledger, path, capsys):
    kept, closed = bound(reference="kept"), bound(reference="closed")
    for binding in (kept, closed):
        ledger.record_binding(binding)
    ledger.mark_settled(closed.token, GONE)
    assert cli.main(["ledger", "--ledger", str(path)]) == 0
    (row,) = json.loads(capsys.readouterr().out)
    assert row["binding"] == kept.to_json()
    assert cli.main(["ledger", "--ledger", str(path), "--all"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 2


def test_the_ledger_command_creates_nothing(path, capsys):
    assert cli.main(["ledger", "--ledger", str(path)]) == 1
    assert "ledger_missing" in capsys.readouterr().err
    assert list(path.parent.iterdir()) == []
