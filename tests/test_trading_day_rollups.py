"""The in-memory cache of what the diagnostics made of the day files. It must never change an
answer. Everything is synthetic."""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest
from tessera_trading import _day_rollups as rollups
from tessera_trading import _paper_seasons as shared
from tessera_trading import contestants, exposure, order_health, performance
from tessera_trading_strategy import daily
from test_trading_performance import _commit, _day
from test_trading_risk_regime import _owner
from test_trading_summary import _agent, _instance, trading
from test_trading_tournament_commitments import SETTINGS, Season

from tessera_control.cut_export_limit import ConfiguredResearchDataStore

__all__ = ["trading"]  # the shared fixture

ROUTES = {
    "contestants": contestants,
    "performance": performance,
    "order-health": order_health,
    "exposure": exposure,
}
REASON = "the cut was lost"
ORDER = {
    "order_id": "plan:N01",
    "plan_id": "plan",
    "name": "N01",
    "side": "buy",
    "quantity": 2.0,
    "filled_quantity": 2.0,
    "fill_price": 10.0,
    "source": "paper_simulated",
}
LIMITS = {"max_gross": 1.0, "max_position_weight": 0.5}
WHOLE = {
    "inputs": {"settings": {"starting_cash": 100.0, "guard_limits": LIMITS}},
    "stages": [{"stage": "paper_fill", "output": {"execution": {"orders": [ORDER]}}}],
}


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """Empty caches, and a clock by which the files just written have not changed for a while."""

    class Later:
        time_ns = staticmethod(lambda: time.time_ns() + 10 * shared.SETTLED_NS)

    shared.clear_day_cache()
    rollups.clear_day_rollups()
    monkeypatch.setattr(shared, "time", Later)
    monkeypatch.setattr(rollups, "time", Later)
    yield
    shared.clear_day_cache()
    rollups.clear_day_rollups()


@pytest.fixture
def season(tmp_path):
    """Three completed days of one contestant and one of another."""
    made = Season(tmp_path / "data", days=8)
    with contextlib.closing(made.ledger):
        made.b = made.contestant("B", {**SETTINGS, "seed": 2})
        for day in made.days[:3]:
            _whole(made, day)
        _whole(made, made.days[0], contestant=made.b)
        _tick()
        yield made


@pytest.fixture
def opened(monkeypatch):
    """The names of the day files that are opened."""
    found, day_file = [], shared._day_file

    def watched(folder, name, *args, **kwargs):
        found.append(name)
        return day_file(folder, name, *args, **kwargs)

    monkeypatch.setattr(shared, "_day_file", watched)
    return found


@pytest.fixture
def ask(tmp_path, trading, season, monkeypatch):
    """The answers of all routes to both callers, with the cache or without it."""
    env, client = _instance(tmp_path)
    callers = {"owner": _owner(env), "agent": _agent(env)}

    def answers(*, cache=True):
        found = {}
        with monkeypatch.context() as patched:
            if not cache:
                for module in ROUTES.values():
                    patched.setattr(module, "day_rollup", lambda *args, **kw: next(a for a in args if callable(a))())
            for route in ROUTES:
                for who, headers in callers.items():
                    answer = client.get(f"/trading/diagnostics/{route}", headers=headers)
                    assert answer.status_code == 200, answer.text
                    found[route, who] = {**answer.json(), "generated_at": None}
        return found

    with client:
        yield answers


def _whole(season, session, equity=100.0, **changes):
    return _day(season, equity, session=session, **{**WHOLE, **changes})


def _tick():
    """Let the file system's clock move on, as ``SETTLED_NS`` does outside of these tests."""
    time.sleep(0.03)


def _path(season, session, suffix="", contestant=None):
    folder = season.root / "tournament/s1/paper-days" / (contestant or season.a)
    return folder / f"{session}{suffix}.json"


def _give_up(season, session):
    body = {
        "format": daily.ABANDONED_FORMAT,
        "status": "abandoned",
        "mode": "paper",
        "season_id": "s1",
        "contestant_id": season.a,
        "session": session,
        "reason": REASON,
    }
    _path(season, session, ".abandoned").write_bytes(daily._sealed(body))


def _pending(season, session):
    _path(season, session, ".pending").write_bytes(b"{}")


def _shown(found, route, who="owner"):
    """The first contestant of an answer."""
    about = found[route, who]["latest_paper_season"]
    return about["books" if route == "exposure" else "contestants"][0]


def _rows(season):
    known = shared.read_season(season.ledger)
    return known, known["contestants"]


def _direct(season, *, owner=True, budget=10**7):
    known, rows = _rows(season)
    return rollups.day_rollup(
        "performance",
        known,
        rows,
        owner,
        budget,
        lambda: performance._contestants(known, rows, owner, budget),
    )


# -- hits ----------------------------------------------------------------------------------


def test_unchanged_files_are_not_opened_again_and_the_answers_are_the_same(ask, opened):
    plain = ask(cache=False)
    first = ask()
    assert rollups.day_rollups_size()[0] == 2 * len(ROUTES)
    opened.clear()
    assert ask() == ask() == first == plain
    assert opened == []
    assert _shown(first, "performance")["paper_days"] == 3
    rollups.clear_day_rollups()
    assert rollups.day_rollups_size() == (0, 0)
    assert ask() == plain and opened


def test_owner_and_agent_are_kept_apart_whoever_asks_first(ask, season):
    _commit(season, season.a, season.days[3])
    _give_up(season, season.days[3])
    _tick()
    found = ask()
    digest = json.loads(_path(season, season.days[2]).read_bytes())["record_digest"]
    assert ask() == found == ask(cache=False)
    for route in ROUTES:
        assert digest in json.dumps(found[route, "owner"])
        assert digest not in json.dumps(found[route, "agent"])
    assert REASON in json.dumps(found["order-health", "owner"])
    assert REASON not in json.dumps(found["order-health", "agent"])
    assert _shown(found, "exposure")["max_gross"]["state"] == "recorded"
    assert _shown(found, "exposure", "agent")["max_gross"]["state"] == "owner_only"


def test_each_result_is_the_callers_own(season, opened):
    first, left = _direct(season)
    before = [row.model_dump() for row in first]
    first[0].paper_days = 99
    first.clear()
    again, _left = _direct(season)
    again[0].latest_equity = -1.0
    opened.clear()
    found = _direct(season)
    assert ([row.model_dump() for row in found[0]], found[1]) == (before, left)
    assert opened == []


@pytest.mark.parametrize("route", ROUTES)
def test_the_posture_and_the_time_are_those_of_each_request(
    tmp_path, trading, season, opened, monkeypatch, route
):
    env, _client = _instance(tmp_path)
    store = ConfiguredResearchDataStore(env.state)
    module, looks = ROUTES[route], []
    in_force = module._in_force
    monkeypatch.setattr(module, "_in_force", lambda *args: looks.append(1) or in_force(*args))
    times = []
    for day in (1, 2, 3):
        opened.clear()
        now = datetime(2030, 1, day, tzinfo=UTC)
        answer = getattr(module, route.replace("-", "_"))(store, owner=True, now=now)
        times.append(answer.generated_at[:10])
    assert opened == []  # the last one came from the cache
    assert times == ["2030-01-01", "2030-01-02", "2030-01-03"] and len(looks) == 3


# -- changes -------------------------------------------------------------------------------


def _rewrite(season):
    path = _path(season, season.days[2])
    before = path.stat()
    _whole(season, season.days[2], 200.0, commit=False)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))  # its ctime still tells


def _replace(season):
    path = _path(season, season.days[2])
    content = path.read_bytes()
    _whole(season, season.days[2], 200.0, commit=False)
    path.rename(path.with_name("new"))
    path.write_bytes(content)
    path.with_name("new").rename(path)


def _link(season):
    path = _path(season, season.days[2])
    path.rename(path.with_name("away"))
    path.symlink_to("away")


def _link_folder(season):
    folder = _path(season, season.days[2]).parent
    folder.rename(folder.with_name("away"))
    folder.symlink_to("away")


def _remove_folder(season):
    folder = _path(season, season.days[2]).parent
    folder.rename(season.root / "away")


def _remove_all(season):
    folder = _path(season, season.days[2]).parent.parent
    folder.rename(season.root / "away")


def _abandon(season):
    _commit(season, season.a, season.days[3])
    _give_up(season, season.days[3])


def _start(season):
    _commit(season, season.a, season.days[3])
    _pending(season, season.days[3])


def _resize(season):
    with _path(season, season.days[1]).open("ab") as file:
        file.write(b" ")


CHANGES = {  # what the contestants' route then says, and of what problem
    "rewritten": (_rewrite, "active", None),
    "replaced": (_replace, "active", None),
    "removed": (lambda s: _path(s, s.days[2]).unlink(), "day_missing", None),
    "an older one removed": (
        lambda s: _path(s, s.days[1]).unlink(),
        "damaged",
        "day_chain_broken",
    ),
    "added": (lambda s: _whole(s, s.days[3]), "active", None),
    "added without an entry": (
        lambda s: _whole(s, s.days[3], commit=False),
        "damaged",
        "day_not_committed",
    ),
    "a link": (_link, "damaged", "day_file_unreadable"),
    "a linked folder": (_link_folder, "damaged", "day_folder_unreadable"),
    "no folder": (_remove_folder, "day_missing", None),
    "no folders at all": (_remove_all, "day_missing", None),
    "damaged": (
        lambda s: _path(s, s.days[2]).write_bytes(b"{}"),
        "damaged",
        "day_record_damaged",
    ),
    "of another size": (_resize, "damaged", "day_record_damaged"),
    "pending": (_start, "waiting_on_paper_day", None),
    "abandoned": (_abandon, "abandoned", None),
    "an entry and no file": (
        lambda s: _commit(s, s.a, s.days[3]),
        "day_missing",
        None,
    ),
}


@pytest.mark.parametrize("change", CHANGES)
def test_a_change_is_seen_at_once_and_the_answers_are_those_without_the_cache(ask, season, change):
    spoil, state, problem = CHANGES[change]
    before = ask()
    _tick()
    spoil(season)
    _tick()
    found = ask()
    assert found != before
    assert ask() == found == ask(cache=False)
    row = _shown(found, "contestants")
    assert (row["state"], row["problem"]) == (state, problem)
    if change in ("rewritten", "replaced"):
        assert _shown(found, "performance")["latest_equity"] == 200.0
        assert _shown(found, "exposure")["cash"] == 100.0


@pytest.mark.parametrize("finish", ["completed", "abandoned"])
def test_a_pending_day_that_ends_is_seen(ask, season, finish):
    day = season.days[3]
    _start(season)
    _tick()
    assert _shown(ask(), "contestants")["state"] == "waiting_on_paper_day"
    _whole(season, day, commit=False) if finish == "completed" else _give_up(season, day)
    _path(season, day, ".pending").unlink()
    _tick()
    found = ask()
    assert ask() == found == ask(cache=False)
    row = _shown(found, "contestants")
    assert row["state"] == {"completed": "active", "abandoned": "abandoned"}[finish]
    assert row["unfinished_session"] is None


def test_a_repaired_file_is_seen_and_a_damaged_one_is_damaged_until_then(ask, season, opened):
    path = _path(season, season.days[2])
    content, good = path.read_bytes(), ask()
    _tick()
    path.write_bytes(content.replace(b"100.0", b"200.0"))
    _tick()
    bad = ask()
    opened.clear()
    assert ask() == bad and opened == []  # the file is as it was, and so is what is said of it
    for route in ROUTES:
        assert _shown(bad, route)["problem"] == "day_record_damaged"
    path.write_bytes(content)
    _tick()
    assert ask() == good


def test_what_could_not_be_read_is_tried_again(season, monkeypatch):
    """The cause can be the process: the file is the same when it can be read again."""
    opens = os.open

    def too_many(name, *args, **kwargs):
        if str(name).endswith(".json"):
            raise OSError(24, "Too many open files")
        return opens(name, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(shared.os, "open", too_many)
        assert _direct(season)[0][0].problem == "day_file_unreadable"
    assert rollups.day_rollups_size() == (0, 0)
    assert _direct(season)[0][0].problem is None


def test_other_facts_of_the_ledger_or_another_limit_are_another_rollup(season):
    everything = _direct(season)
    size = _path(season, season.days[2]).stat().st_size
    little = _direct(season, budget=2 * size + 20)
    assert everything[0][0].paper_days_truncated is False
    assert little[0][0].paper_days_truncated and little[0][0].budget_reached
    known, rows = _rows(season)
    known["committed"].remove((season.a, season.days[2]))

    def read():
        return performance._contestants(known, rows, True, 10**7)

    found = rollups.day_rollup("performance", known, rows, True, 10**7, read)
    assert found[0][0].problem == "day_not_committed"
    assert _direct(season) == everything


# -- what is not kept ----------------------------------------------------------------------


def test_files_that_changed_just_now_are_not_kept(season, monkeypatch):
    root = season.root / "tournament/s1"
    places = [root, *root.glob("paper-days"), *root.glob("paper-days/**/*")]
    changed = max(path.stat().st_ctime_ns for path in places)
    for age, kept in ((-1, 0), (0, 0), (shared.SETTLED_NS - 1, 0), (shared.SETTLED_NS, 1)):
        monkeypatch.setattr(rollups.time, "time_ns", lambda age=age: changed + age)
        _direct(season)
        assert rollups.day_rollups_size()[0] == kept


def test_files_that_change_during_the_work_are_not_kept(season):
    known, rows = _rows(season)

    def read():
        found = performance._contestants(known, rows, True, 10**7)
        _whole(season, season.days[2], 200.0, commit=False)
        return found

    found, _left = rollups.day_rollup("performance", known, rows, True, 10**7, read)
    assert found[0].latest_equity == 100.0
    assert rollups.day_rollups_size() == (0, 0)
    assert _direct(season)[0][0].latest_equity == 200.0


def test_a_folder_with_too_many_files_is_not_kept(season, monkeypatch):
    monkeypatch.setattr(rollups, "MAX_DAY_ENTRIES", 2)
    assert _direct(season) == _direct(season)
    assert rollups.day_rollups_size() == (0, 0)


def test_a_failure_is_raised_and_the_next_request_does_the_work(season):
    known, rows = _rows(season)

    def fail():
        raise MemoryError

    with pytest.raises(MemoryError):
        rollups.day_rollup("performance", known, rows, True, 10**7, fail)
    assert rollups._running == {} == rollups._looks
    assert _direct(season)[0][0].paper_days == 3


# -- bounds --------------------------------------------------------------------------------


def test_the_rollups_are_bounded_and_the_least_recently_used_go_first(season, opened, monkeypatch):
    monkeypatch.setattr(rollups, "MAX_ROLLUPS", 2)
    for budget in (10**6, 10**7, 10**6, 10**8):  # the second goes
        _direct(season, budget=budget)
        assert rollups.day_rollups_size()[0] <= 2
    opened.clear()
    _direct(season, budget=10**6)
    assert opened == []
    _direct(season, budget=10**7)
    assert opened


def test_the_bytes_that_are_kept_are_bounded(season, monkeypatch):
    _direct(season)
    _count, size = rollups.day_rollups_size()
    assert size > rollups.ENTRY_BYTES
    monkeypatch.setattr(rollups, "MAX_ROLLUP_BYTES", size + 8)
    _direct(season, budget=10**7 + 1)
    assert rollups.day_rollups_size()[0] == 1
    monkeypatch.setattr(rollups, "MAX_ROLLUP_BYTES", size // 2)
    _direct(season, budget=10**7 + 2)  # too large to be kept, and nothing goes for it
    assert rollups.day_rollups_size()[0] == 1


# -- threads -------------------------------------------------------------------------------


def test_of_requests_at_once_one_does_the_work(season):
    known, rows = _rows(season)
    start, calls = threading.Barrier(8), []

    def read():
        calls.append(1)
        time.sleep(0.1)
        return performance._contestants(known, rows, True, 10**7)

    def request(_number):
        start.wait(timeout=30)
        return rollups.day_rollup("performance", known, rows, True, 10**7, read)

    with ThreadPoolExecutor(8) as pool:
        found = list(pool.map(request, range(8)))
    assert len(calls) == 1 and all(one == found[0] for one in found)
    assert len({id(one[0][0]) for one in found}) == 8
    assert rollups._running == {} == rollups._looks


def test_a_look_serves_only_requests_that_came_before_it_began(season, monkeypatch):
    """One that comes during a look may follow a change that this look missed."""
    began, go_on, looks, look = threading.Event(), threading.Event(), [], rollups._look

    def slow(folder, idents):
        looks.append(1)
        found = look(folder, idents)
        if len(looks) == 1:
            began.set()
            assert go_on.wait(timeout=30)
        return found

    monkeypatch.setattr(rollups, "_look", slow)
    known, rows = _rows(season)
    asked = (known["folder"], tuple(row["contestant_id"] for row in rows))
    with ThreadPoolExecutor(4) as pool:
        first = pool.submit(rollups._shared_look, *asked)
        assert began.wait(timeout=30)
        _whole(season, season.days[2], 200.0, commit=False)
        later = [pool.submit(rollups._shared_look, *asked) for _ in range(3)]
        until = time.monotonic() + 30
        while rollups._looks[str(asked[0]), asked[1]].users < 4 and time.monotonic() < until:
            time.sleep(0.001)
        go_on.set()
        before = first.result(timeout=30)
        after = [one.result(timeout=30) for one in later]
    assert after == [look(*asked)] * 3 and before != after[0]
    assert len(looks) == 2  # the three share one
    assert rollups._looks == {}
