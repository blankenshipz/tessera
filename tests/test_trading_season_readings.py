"""The in-memory cache of verified season-ledger readings. It must never change an answer.
Everything is synthetic."""

from __future__ import annotations

import contextlib
import os
import shutil
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from tessera_trading import (
    _season_readings as readings,
)
from tessera_trading import (
    contestants,
    inspection,
    paper_activity,
    promotion_readiness,
    risk_regime,
)
from tessera_trading._paper_seasons import read_season
from tessera_trading_tournament.season_ledger import TABLES, SeasonLedger
from test_trading_risk_regime import _owner
from test_trading_summary import _agent, _instance, trading
from test_trading_tournament_commitments import SETTINGS, Season

__all__ = ["trading"]  # the shared fixture

READERS = [
    read_season,
    contestants._season,
    promotion_readiness._season,
    paper_activity._season,
    risk_regime._season,
    risk_regime._last_recorded,
]


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """An empty cache, and a clock by which a ledger just written has not changed for a while."""

    class Later:
        time_ns = staticmethod(lambda: time.time_ns() + 10 * readings.SETTLED_NS)

    readings.clear_season_readings()
    monkeypatch.setattr(readings, "time", Later)
    yield
    readings.clear_season_readings()


@pytest.fixture
def season(tmp_path):
    made = Season(tmp_path / "data")
    with contextlib.closing(made.ledger):
        made.commit(made.a, made.days[0])
        yield made


@pytest.fixture
def opens(monkeypatch):
    """The ledgers that are really opened."""
    found, read = [], inspection._read_ledger

    def read_ledger(root, season_id, use):
        found.append(season_id)
        return read(root, season_id, use)

    monkeypatch.setattr(inspection, "_read_ledger", read_ledger)
    return found


def _read(season, read=read_season):
    return inspection._read_kept_ledger(season.root, "s1", read)


def _refusal(season):
    with pytest.raises(inspection._Refused) as caught:
        _read(season)
    return caught.value.state, caught.value.problem


def _store(root):
    return SimpleNamespace(data_config=lambda: SimpleNamespace(data_root=str(root)))


def _tick():
    """Let the file system's clock move on, as ``SETTLED_NS`` does outside of these tests."""
    time.sleep(0.03)


def _tamper(
    path, statement="UPDATE contestants SET payload_json = replace(payload_json, 'A', 'B')"
):
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        for table in TABLES:
            for verb in ("update", "delete"):
                db.execute(f"DROP TRIGGER IF EXISTS {table}_no_{verb}")
        assert db.execute(statement).rowcount


@pytest.mark.parametrize("read", READERS)
def test_an_unchanged_ledger_is_opened_once_and_gives_the_same(season, opens, read):
    direct = inspection._read_ledger(season.root, "s1", read)
    opens.clear()
    assert [_read(season, read) for _ in range(3)] == [direct] * 3
    assert opens == ["s1"]


def test_a_warm_diagnostic_opens_no_ledger(season, opens, monkeypatch):
    store = _store(season.root)
    first = risk_regime.latest_season(store, read_season)
    assert first[0] == "ok" and opens == ["s1", "s1"]  # when it was last written, and the season

    def refuse(*_args, **_kwargs):
        raise AssertionError("the ledger was opened")

    monkeypatch.setattr(inspection.sqlite3, "connect", refuse)
    assert risk_regime.latest_season(store, read_season) == first


def test_the_routes_answer_the_same_cold_and_warm(tmp_path, trading, opens):
    made = Season(tmp_path / "data")
    with contextlib.closing(made.ledger):
        made.commit(made.a, made.days[0])
    env, client = _instance(tmp_path)
    with client:
        for headers in (_owner(env), _agent(env)):
            for name in ("contestants", "performance", "order-health", "exposure"):
                found = []
                for _ in range(2):
                    answer = client.get(f"/trading/diagnostics/{name}", headers=headers)
                    assert answer.status_code == 200, answer.text
                    found.append({**answer.json(), "generated_at": None})
                assert found[0] == found[1]
                assert found[0]["latest_paper_season"]["state"] == "ok"
    # When it was last written, the reading that three routes share, and that of the contestants.
    assert len(opens) == 3


def test_an_append_is_seen_at_once(season, opens):
    assert len(_read(season)["committed"]) == 1
    _tick()
    season.commit(season.a, season.days[1])
    assert len(_read(season)["committed"]) == 2
    assert len(_read(season)["committed"]) == 2
    assert opens == ["s1", "s1"]


def test_a_tampered_row_is_refused_at_once_and_each_time(season, opens):
    _read(season)
    _tick()
    _tamper(season.ledger.path)
    assert [_refusal(season) for _ in range(3)] == [("refused", "ledger_tampered")] * 3
    assert len(opens) == 4  # a failure is not kept


def test_a_change_in_place_with_the_same_size_and_mtime_is_seen(season):
    _read(season)
    path, before = season.ledger.path, season.ledger.path.stat()
    content = path.read_bytes()
    assert b'"label":"A"' in content
    _tick()
    with path.open("r+b") as file:
        file.write(content.replace(b'"label":"A"', b'"label":"Z"'))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    assert _refusal(season) == ("refused", "ledger_tampered")


def test_a_replaced_ledger_is_read_anew_and_a_deleted_one_is_not_served(season, tmp_path, opens):
    _read(season)
    path, copy = season.ledger.path, tmp_path / "copy.sqlite"
    shutil.copy2(path, copy)
    with contextlib.closing(sqlite3.connect(copy)) as db:
        db.execute("PRAGMA user_version = 99")
    _tick()
    os.replace(copy, path)
    assert _refusal(season) == ("refused", "ledger_version_unsupported")
    path.unlink()
    assert _refusal(season) == ("season_not_found", None)
    assert len(opens) == 3


@pytest.mark.parametrize("linked", ["ledger.sqlite", "season", "tournament"])
def test_a_link_to_the_same_ledger_is_refused(season, tmp_path, linked):
    _read(season)
    path = season.ledger.path
    target = {"ledger.sqlite": path, "season": path.parent, "tournament": path.parent.parent}
    moved = tmp_path / "moved"
    target[linked].rename(moved)
    target[linked].symlink_to(moved)
    assert _refusal(season) == ("season_not_found", None)


def test_another_season_folder_under_the_same_name_is_read_anew(season, tmp_path):
    other = Season(tmp_path / "other")
    other.contestant("B", {**SETTINGS, "extra": 1})
    other.ledger.close()
    assert len(_read(season)["contestants"]) == 1
    folder = season.ledger.path.parent
    folder.rename(tmp_path / "before")
    other.ledger.path.parent.rename(folder)
    assert len(_read(season)["contestants"]) == 2


@pytest.mark.parametrize("suffix", ["-journal", "-wal", "-shm"])
def test_a_ledger_with_a_journal_is_neither_kept_nor_served(season, opens, suffix):
    _read(season)
    beside = season.ledger.path.with_name("ledger.sqlite" + suffix)
    beside.touch()  # an empty one holds nothing, so the ledger can still be read
    _read(season)
    _read(season)
    assert len(opens) == 3


def test_a_write_in_a_log_is_seen_while_the_ledger_file_is_the_same(season):
    with contextlib.closing(sqlite3.connect(season.ledger.path)) as db:
        assert db.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
        _read(season)
        season.commit(season.a, season.days[1])
        assert season.ledger.path.with_name("ledger.sqlite-wal").stat().st_size
        assert len(_read(season)["committed"]) == 2


def test_a_ledger_that_changed_just_now_is_not_kept(season, opens, monkeypatch):
    monkeypatch.setattr(readings, "time", time)
    _read(season)
    _read(season)
    assert len(opens) == 2
    assert readings.season_readings_size() == (0, 0)


def test_a_ledger_that_changes_while_it_is_read_is_not_kept(season):
    def read(ledger):
        found = read_season(ledger)
        os.utime(season.ledger.path)
        return found

    _tick()
    _read(season, read)
    assert readings.season_readings_size() == (0, 0)


def test_a_cutoff_that_passes_ends_a_reading(season, opens, monkeypatch):
    """The gates depend on which cutoffs have passed, and no write marks that moment."""
    at = {"now": datetime(2030, 1, 1, 13, tzinfo=UTC)}

    class Moved(datetime):
        @classmethod
        def now(cls, tz=None):
            return at["now"]

    monkeypatch.setattr(readings, "datetime", Moved)
    created = SeasonLedger.__init__
    monkeypatch.setattr(
        SeasonLedger,
        "__init__",
        lambda self, path, clock=None: created(self, path, lambda: at["now"]),
    )

    def days(hour, day=1):
        at["now"] = datetime(2030, 1, day, hour, tzinfo=UTC)
        kept = _read(season, promotion_readiness._season)
        assert kept == inspection._read_ledger(season.root, "s1", promotion_readiness._season)
        opens.pop()  # that of the comparison
        return kept["contestants"][0].non_void_days, len(opens)

    assert [days(12), days(13)] == [(0, 1), (0, 1)]
    assert [days(14), days(15), days(13, 2)] == [(1, 2), (1, 2), (1, 2)]
    assert [days(14, 3), days(23, 3)] == [(3, 3), (3, 3)]
    assert days(13) == (0, 4)  # a clock that was set back


def test_what_a_caller_changes_is_its_own(season):
    expected = inspection._read_ledger(season.root, "s1", contestants._season)
    for _ in range(3):  # the first is the one that was read
        found = _read(season, contestants._season)
        assert found == expected
        found["contestants"][0]["label"] = "changed"
        found["committed"].clear()
        found["entries"].clear()
        found["gates"]["contestants"][0].gates.clear()
        found.pop("folder")


def test_the_readings_are_bounded_and_the_least_recently_used_go_first(season, opens, monkeypatch):
    monkeypatch.setattr(readings, "MAX_READINGS", 2)
    first, second, third = READERS[:3]
    for read in (first, second, first, third):
        _read(season, read)
    assert readings.season_readings_size()[0] == 2
    opens.clear()
    _read(season, first)
    assert not opens
    _read(season, second)
    assert opens == ["s1"]


def test_the_bytes_that_are_kept_are_bounded(season, opens, monkeypatch):
    _read(season)
    _count, size = readings.season_readings_size()
    assert size > readings.ENTRY_BYTES
    readings.clear_season_readings()
    assert readings.season_readings_size() == (0, 0)
    monkeypatch.setattr(readings, "MAX_READING_BYTES", size)
    for read in READERS:
        _read(season, read)
        assert readings.season_readings_size()[1] <= size
    monkeypatch.setattr(readings, "MAX_READING_BYTES", size - 1)
    readings.clear_season_readings()
    _read(season)
    assert readings.season_readings_size() == (0, 0)


def _together(season, read, count=8):
    """``read`` by threads that all ask while the first of them is still reading."""
    with ThreadPoolExecutor(count) as pool:
        return [
            f.exception() or f.result()
            for f in [pool.submit(_read, season, read) for _ in range(count)]
        ]


def test_concurrent_requests_share_one_verification(season, opens):
    def read(ledger):
        time.sleep(0.2)
        return read_season(ledger)

    assert _together(season, read) == [read_season(season.ledger)] * 8
    assert opens == ["s1"]
    assert not readings._running


def test_those_who_wait_for_a_failure_read_for_themselves(season, opens):
    _tick()
    _tamper(season.ledger.path)

    def read(ledger):
        time.sleep(0.1)
        return read_season(ledger)

    found = _together(season, read)
    assert {(type(one), one.state, one.problem) for one in found} == {
        (inspection._Refused, "refused", "ledger_tampered")
    }
    assert len(opens) == 8
    assert not readings._running


def test_a_reading_of_one_ledger_does_not_wait_for_another(season, tmp_path):
    other = Season(tmp_path / "other")
    other.ledger.close()
    begun, finish = threading.Event(), threading.Event()

    def slow(ledger):
        begun.set()
        assert finish.wait(10)
        return read_season(ledger)

    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(_read, season, slow)
        assert begun.wait(10)
        assert _read(other)["season_id"] == "s1"
        assert not waiting.done()
        finish.set()
        assert waiting.result(10) == read_season(season.ledger)
