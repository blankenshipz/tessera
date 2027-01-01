"""The read budget of a Trading diagnostic at its real size: a heavy season is read whole, cold and
warm, and a hostile one is not read past the limit. Everything is synthetic."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import pytest
from tessera_trading import _paper_seasons as shared
from tessera_trading import contestants, exposure, order_health, performance
from tessera_trading_strategy import daily

MIB = 1024 * 1024
FIRST_LOOK = order_health.MAX_TOTAL_BYTES - order_health.SECOND_LOOK_BYTES
DIAGNOSTICS = (contestants, performance, order_health)
# Exposure reads only the newest day of each contestant and has no limit of its own for an answer.
ROUTES = (*DIAGNOSTICS, exposure)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """An empty cache, and a clock by which the files just written have not changed for a while."""

    class Later:
        time_ns = staticmethod(lambda: time.time_ns() + 10 * shared.SETTLED_NS)

    shared.clear_day_cache()
    monkeypatch.setattr(shared, "time", Later)
    yield
    shared.clear_day_cache()


@pytest.fixture
def reads(monkeypatch):
    """The size of every day file that is really read."""
    found, read = [], shared._read_bytes

    def read_bytes(file, limit):
        content = read(file, limit)
        found.append(len(content))
        return content

    monkeypatch.setattr(shared, "_read_bytes", read_bytes)
    return found


def _season(root, holders, days):
    """What ``read_season`` gives for a ledger with an entry for every day."""
    idents = [f"{number:064x}" for number in range(1, holders + 1)]
    sessions = [str(date(2030, 1, 1) + timedelta(days=day)) for day in range(days)]
    for ident in idents:
        (root / "paper-days" / ident).mkdir(parents=True)
    return {
        "folder": root,
        "season_id": "s1",
        "contestants": [{"contestant_id": ident, "label": ident[-2:]} for ident in idents],
        "committed": {(ident, session) for ident in idents for session in sessions},
    }, sessions


def _write_days(season, sessions, size):
    """A whole chain of days for everyone, each file with a forecast of ``size`` characters."""
    total = 0
    for row in season["contestants"]:
        ident, previous = row["contestant_id"], None
        for session in sessions:
            order = {
                "order_id": "plan:N01",
                "plan_id": "plan",
                "name": "N01",
                "side": "buy",
                "quantity": 1.0,
                "filled_quantity": 1.0,
                "fill_price": 10.0,
                "source": "paper_simulated",
            }
            fill = str(date.fromisoformat(session) + timedelta(days=1))
            body = {
                "format": daily.DAY_FORMAT,
                "status": "completed",
                "mode": "paper",
                "synthetic": True,
                "season_id": season["season_id"],
                "contestant_id": ident,
                "session": session,
                "fill_session": fill,
                "previous_record": previous,
                "inputs": {"settings": {"starting_cash": 100.0}},
                "stages": [
                    {"stage": "forecast", "output": {"rows": "x" * size}},
                    {"stage": "paper_fill", "output": {"execution": {"orders": [order]}}},
                ],
                "book_after": {"session": fill, "positions": {}, "cash": 100.0, "marks": {}},
            }
            content = daily._sealed(body)
            previous = shared.json.loads(content)["record_digest"]
            (season["folder"] / "paper-days" / ident / f"{session}.json").write_bytes(content)
            total += len(content)
    return total


def _rows(diagnostic, season):
    """``(what is said of each contestant, what is left of the first look)``"""
    if diagnostic is exposure:
        books = [exposure._book(season, row, True) for row in season["contestants"]]
        return [book.model_dump() for book in books], None
    found, left = diagnostic._contestants(season, season["contestants"], True, FIRST_LOOK)
    if diagnostic is contestants:
        return [one.damage or one._history() for one in found], left
    return [one.model_dump() for one in found], left


def test_ten_contestants_with_sixty_heavy_days_are_read_whole_cold_and_warm(tmp_path, reads):
    season, sessions = _season(tmp_path, holders=10, days=60)
    total = _write_days(season, sessions, 130_000)
    assert 74 * MIB < total < FIRST_LOOK
    for diagnostic in DIAGNOSTICS:
        shared.clear_day_cache()
        reads.clear()
        cold, left = _rows(diagnostic, season)
        assert sum(reads) == FIRST_LOOK - left  # cold, what is charged is what is read
        if diagnostic is order_health:
            assert {row["paper_days"] for row in cold} == {order_health.MAX_DAYS}
        else:
            assert left == FIRST_LOOK - total
            assert not any(row["budget_reached"] for row in cold)
        if diagnostic is contestants:
            assert {(row["state"], row["days_verified"]) for row in cold} == {("active", 60)}
            assert not any(row["verification_truncated"] for row in cold)
        if diagnostic is performance:
            assert {(row["state"], row["flat_days"]) for row in cold} == {("recorded", 60)}
            assert not any(row["paper_days_truncated"] for row in cold)
        files, kept = shared.day_cache_size()
        assert files == len(reads) and kept < 2 * MIB  # the forecasts are not kept
        reads.clear()
        assert _rows(diagnostic, season) == (cold, left)  # the same answer and the same charge
        assert reads == []


@pytest.mark.parametrize("diagnostic", DIAGNOSTICS)
def test_the_largest_files_allowed_are_not_read_past_the_limit(tmp_path, reads, diagnostic):
    season, sessions = _season(tmp_path, holders=20, days=2)
    for ident, session in season["committed"]:
        with open(tmp_path / "paper-days" / ident / f"{session}.json", "wb") as file:
            file.truncate(shared.MAX_DAY_BYTES)  # a sparse file, which takes no room on the disk
    rows, left = _rows(diagnostic, season)
    assert sum(reads) == FIRST_LOOK - left == FIRST_LOOK == 7 * shared.MAX_DAY_BYTES
    assert sorted(row["state"] for row in rows if "state" in row) == (
        ["damaged"] * 7 + ["not_read"] * 13
    )
    assert shared.day_cache_size() == (0, 0)


@pytest.mark.parametrize("diagnostic", DIAGNOSTICS)
def test_a_file_over_the_limit_is_refused_unread(tmp_path, reads, diagnostic):
    season, [session] = _season(tmp_path, holders=1, days=1)
    [row] = season["contestants"]
    with open(tmp_path / "paper-days" / row["contestant_id"] / f"{session}.json", "wb") as file:
        file.truncate(shared.MAX_DAY_BYTES + 1)
    [found], left = _rows(diagnostic, season)
    assert (found["state"], found["problem"]) == ("damaged", "day_file_too_large")
    assert (reads, left) == ([], FIRST_LOOK)


# -- requests at the same time -------------------------------------------------------------


def _at_once(count, work):
    """What each of ``count`` threads returns that begin ``work`` together."""
    start = threading.Barrier(count)

    def run(number):
        start.wait(timeout=30)
        return work(number)

    with ThreadPoolExecutor(count) as pool:
        return list(pool.map(run, range(count), timeout=60))


def _busy(monkeypatch):
    """The most threads that ever read or verified a file without a kept record at once."""
    lock, now, most = threading.Lock(), [0], [0]

    def counted(work):
        def run(*args):
            with lock:
                now[0] += 1
                most[0] = max(most[0], now[0])
            try:
                time.sleep(0.001)  # lets another thread in, if one may come in
                return work(*args)
            finally:
                with lock:
                    now[0] -= 1

        return run

    monkeypatch.setattr(shared, "_read_bytes", counted(shared._read_bytes))
    monkeypatch.setattr(shared, "_is_sealed", counted(shared._is_sealed))
    return most


def test_cold_requests_at_once_read_each_file_once_and_one_at_a_time(tmp_path, reads, monkeypatch):
    season, sessions = _season(tmp_path, holders=4, days=6)
    _write_days(season, sessions, 1000)
    most = _busy(monkeypatch)
    alone = [_rows(diagnostic, season) for diagnostic in ROUTES]
    assert {book["state"] for book in alone[-1][0]} == {"recorded"}
    shared.clear_day_cache()
    reads.clear()
    found = _at_once(12, lambda number: _rows(ROUTES[number % 4], season))
    assert found == alone * 3
    assert len(reads) == 24
    assert most == [1]


def test_damaged_files_are_verified_one_at_a_time_too(tmp_path, reads, monkeypatch):
    season, [session] = _season(tmp_path, holders=3, days=1)
    for row in season["contestants"]:
        path = tmp_path / "paper-days" / row["contestant_id"] / f"{session}.json"
        path.write_bytes(b'{"format": 1}')
    most = _busy(monkeypatch)
    for rows, _left in _at_once(8, lambda number: _rows(ROUTES[number % 4], season)):
        assert {row["problem"] for row in rows} == {"day_record_damaged"}
    assert len(reads) == 24  # a failure is not kept
    assert most == [1]
    assert not shared._turn.locked()


@pytest.fixture
def one_day(tmp_path):
    """``(a call of read_day, the file)``"""
    season, [session] = _season(tmp_path, holders=1, days=1)
    _write_days(season, [session], 10)
    [row] = season["contestants"]
    path = tmp_path / "paper-days" / row["contestant_id"] / f"{session}.json"
    folder = shared.open_day_folder(tmp_path, row["contestant_id"])

    def read(use=lambda record: record["record_digest"], **holder):
        return shared.read_day(folder, path.name, session, holder, use)

    yield read, path
    shared.os.close(folder)


def _waiting(monkeypatch):
    """An event for the first look at a file, after which a reader without a record waits."""
    looked, look = threading.Event(), shared._day_file

    def day_file(*args, **options):
        try:
            return look(*args, **options)
        finally:
            looked.set()

    monkeypatch.setattr(shared, "_day_file", day_file)
    return looked


def test_a_kept_record_does_not_wait_for_a_turn(one_day, reads):
    read, _path = one_day
    digest = read()
    with shared._turn, ThreadPoolExecutor(1) as pool:
        assert pool.submit(read).result(timeout=30) == digest
    assert len(reads) == 1


@pytest.mark.parametrize("fails", ["open", "read", "verify", "use"])
def test_a_failure_gives_the_turn_back(one_day, monkeypatch, fails):
    read, path = one_day

    def fail(*_args):
        raise MemoryError

    with monkeypatch.context() as patched:
        if fails == "open":
            path.rename(path.with_suffix(".away"))
        elif fails != "use":
            patched.setattr(shared, {"read": "_read_bytes", "verify": "_is_sealed"}[fails], fail)
        with pytest.raises(shared.Damaged if fails == "open" else MemoryError):
            read(*([fail] if fails == "use" else []))
    assert not shared._turn.locked()
    if fails == "open":
        path.with_suffix(".away").rename(path)
    assert read()


@pytest.mark.parametrize("change", ["link", "gone", "other"])
def test_a_request_that_waited_looks_at_the_file_anew(one_day, monkeypatch, change):
    read, path = one_day
    looked = _waiting(monkeypatch)
    with ThreadPoolExecutor(1) as pool:
        with shared._turn:
            waits = pool.submit(read)
            assert looked.wait(timeout=30)
            content = path.read_bytes()
            path.unlink()
            if change == "link":
                path.with_suffix(".target").write_bytes(content)
                path.symlink_to(path.with_suffix(".target"))
            if change == "other":
                path.write_bytes(content.replace(b"xxx", b"yyy"))  # its digest is wrong
        with pytest.raises(shared.Damaged) as refused:
            waits.result(timeout=30)
    wanted = "day_record_damaged" if change == "other" else "day_file_unreadable"
    assert refused.value.problem == wanted


def test_a_request_that_waited_checks_the_record_for_itself(one_day, monkeypatch):
    read, _path = one_day
    looked = _waiting(monkeypatch)
    with ThreadPoolExecutor(1) as pool:
        with shared._turn:
            waits = pool.submit(read, season_id="another")
            assert looked.wait(timeout=30)
        with pytest.raises(shared.Damaged) as refused:
            waits.result(timeout=30)
    assert refused.value.problem == "day_record_foreign"
    first, second = read(lambda record: record), read(lambda record: record)
    assert first == second and first is not second
