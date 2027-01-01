"""The in-memory cache of verified paper-day files. It must never change an answer. Everything is
synthetic."""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from tessera_trading import _paper_seasons as shared
from tessera_trading import exposure as exposure_diagnostic
from tessera_trading import order_health as orders_diagnostic
from tessera_trading.exposure_surfaces import EXPOSURE_PATH
from tessera_trading.order_health_surfaces import ORDER_HEALTH_PATH
from tessera_trading_strategy import daily
from test_trading_risk_regime import _owner
from test_trading_summary import _agent, _instance, trading
from test_trading_tournament_commitments import SETTINGS, Season

__all__ = ["trading"]  # the shared fixture

FILL = "2030-02-01"
REASON = "the cut was lost"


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
def season(tmp_path):
    made = Season(tmp_path / "data", days=8)
    with contextlib.closing(made.ledger):
        yield made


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


def _sealed(season, session, *, contestant=None, size=2.0, **changes):
    """A day that both diagnostics can read."""
    order = {
        "order_id": "plan:N01",
        "plan_id": "plan",
        "name": "N01",
        "side": "buy",
        "quantity": size,
        "filled_quantity": size,
        "fill_price": 10.0,
        "source": "paper_simulated",
    }
    limits = {"max_gross": 1.0, "max_position_weight": 0.5}
    body = {
        "format": daily.DAY_FORMAT,
        "status": "completed",
        "mode": "paper",
        "synthetic": True,
        "season_id": "s1",
        "contestant_id": contestant or season.a,
        "session": session,
        "fill_session": FILL,
        "inputs": {"settings": {"guard_limits": limits}},
        "stages": [{"stage": "paper_fill", "output": {"execution": {"orders": [order]}}}],
        "book_after": {
            "session": FILL,
            "positions": {"N01": size},
            "cash": 100.0,
            "marks": {"N01": 10.0},
        },
        **changes,
    }
    return daily._sealed(body)


def _put(season, name, content, contestant=None):
    folder = season.root / "tournament/s1/paper-days" / (contestant or season.a)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(content)
    return path


def _day(season, session=None, *, contestant=None, **changes):
    session = session or season.days[0]
    season.commit(contestant or season.a, session)
    content = _sealed(season, session, contestant=contestant, **changes)
    return _put(season, f"{session}.json", content, contestant)


def _given_up(season, session):
    season.commit(season.a, session)
    changes = {"format": daily.ABANDONED_FORMAT, "status": "abandoned", "reason": REASON}
    return _put(season, f"{session}.abandoned.json", _sealed(season, session, **changes))


def _overwrite(path, content):
    """Write in place, until the file system's clock has moved on."""
    before = path.stat().st_ctime_ns
    while path.stat().st_ctime_ns == before:
        time.sleep(0.001)
        path.write_bytes(content)


def _books(season, *, owner=False):
    known = shared.read_season(season.ledger)
    rows = known["contestants"]
    return [exposure_diagnostic._book(known, row, owner).model_dump() for row in rows]


def _orders(season, *, owner=False, budget=orders_diagnostic.MAX_TOTAL_BYTES):
    """``(the contestants, what is left of the budget)``"""
    known = shared.read_season(season.ledger)
    found, left = orders_diagnostic._contestants(known, known["contestants"], owner, budget)
    return [row.model_dump() for row in found], left


def _both(season):
    return _books(season, owner=True), _orders(season, owner=True)


def _cold(season):
    shared.clear_day_cache()
    return _both(season)


@contextlib.contextmanager
def _folder(path):
    folder = os.open(path, shared._FOLDER)
    try:
        yield folder
    finally:
        os.close(folder)


def _record(season, path, **changes):
    asked = {"season_id": "s1", "contestant_id": season.a, "size": None, **changes}
    holder = {name: asked[name] for name in ("season_id", "contestant_id")}
    session = asked.get("session", path.name[:10])
    with _folder(path.parent) as folder:
        content = shared.read_day_file(folder, path.name, asked["size"])
    return shared.read_day_record(
        content,
        session,
        holder,
        asked.get("kind", daily.DAY_FORMAT),
        asked.get("status", "completed"),
    )


# -- hits ----------------------------------------------------------------------------------


def test_unchanged_files_are_read_once_for_both_diagnostics(season, reads):
    paths = [_day(season, day) for day in season.days[:3]]
    _given_up(season, season.days[3])
    first = _both(season)
    assert len(reads) == 4  # the exposure's one file is among the three days
    assert _both(season) == first
    assert len(reads) == 4
    assert first[0][0]["gross_exposure"] == 20.0 and first[1][0][0]["paper_days"] == 3
    files, size = shared.day_cache_size()
    assert files == 4 and size > 4 * shared.ENTRY_BYTES
    assert sum(reads) > sum(path.stat().st_size for path in paths)
    shared.clear_day_cache()
    assert shared.day_cache_size() == (0, 0)


def test_a_hit_is_not_verified_again_and_other_rules_are(season, reads, monkeypatch):
    path = _day(season)
    checks, canonical = [], shared._canonical
    monkeypatch.setattr(shared, "_canonical", lambda value: checks.append(1) or canonical(value))
    _record(season, path)
    made = len(checks)
    _record(season, path)
    assert len(checks) == made > 0
    for changes, problem in (
        ({"season_id": "s2"}, "day_record_foreign"),
        ({"contestant_id": "0" * 64}, "day_record_foreign"),
        ({"session": season.days[1]}, "day_record_damaged"),
        ({"kind": daily.ABANDONED_FORMAT}, "day_record_damaged"),
        ({"status": "abandoned"}, "day_record_damaged"),
    ):
        with pytest.raises(shared.Damaged) as refused:
            _record(season, path, **changes)
        assert refused.value.problem == problem
    assert len(reads) == 1


def test_each_record_is_the_callers_own(season, reads):
    path = _day(season)
    first, second = _record(season, path), _record(season, path)
    assert first == second and len(reads) == 1
    second["book_after"]["positions"]["N01"] = -1.0
    second.clear()
    assert _record(season, path) == first


def test_a_file_that_changed_just_now_is_not_kept(season, reads, monkeypatch):
    path = _day(season)
    changed = path.stat().st_ctime_ns
    for age, kept in ((-1, 0), (0, 0), (shared.SETTLED_NS - 1, 0), (shared.SETTLED_NS, 1)):
        monkeypatch.setattr(shared.time, "time_ns", lambda age=age: changed + age)
        _record(season, path)
        assert shared.day_cache_size()[0] == kept
    assert len(reads) == 4


def _with_forecasts(season, session, rows=2000, **changes):
    """A day as it really is: nearly all of it is the output of a stage that nothing reads."""
    stages = json.loads(_sealed(season, session))["stages"]
    forecast = {"rows": [{"name": f"N{row}", "mean": row / 7} for row in range(rows)]}
    trimmed = {"trimmed": True, "interventions": [{"rule": "max_gross"}]}
    stages = [
        {"stage": "forecast", "output": forecast},
        {"stage": "guard", "output": trimmed},
        *stages,
        {"stage": "reconcile", "output": {"orders": 1}},
    ]
    return _day(season, session, stages=stages, **changes)


def test_a_compact_hit_has_all_that_is_read_of_the_file(season, reads):
    path = _with_forecasts(season, season.days[0])
    whole = json.loads(path.read_bytes())
    cold, warm = _record(season, path), _record(season, path)
    assert cold == warm and len(reads) == 1
    names = [stage["stage"] for stage in whole["stages"]]
    assert names == ["forecast", "guard", "paper_fill", "reconcile"]
    assert warm["stages"] == [{"stage": "forecast", "output": {}}, *whole["stages"][1:]]
    assert {**warm, "stages": None} == {**whole, "stages": None}
    assert orders_diagnostic._completed(warm) == orders_diagnostic._completed(whole)
    warm["stages"][2]["output"]["execution"]["orders"].clear()
    warm["inputs"]["settings"].clear()
    assert _record(season, path) == cold
    files, size = shared.day_cache_size()
    assert files == 1 and size < 4096 < path.stat().st_size // 10


@pytest.mark.parametrize(
    "stages",
    [
        None,
        {},
        ["forecast"],
        [{"stage": "forecast"}],
        [{"stage": "forecast", "output": [1]}],
        [{"stage": "", "output": {"rows": []}}],
        [{"stage": 7, "output": {"rows": []}}],
        [{"stage": "\ud800", "output": {"rows": []}}],
        [{"stage": "forecast", "output": {"rows": []}}] * 2,
        [{"stage": "forecast", "output": {"rows": []}}],
    ],
)
def test_stages_that_cannot_be_used_are_the_same_problem_as_of_the_whole_record(
    season, reads, stages
):
    path = _day(season, stages=stages)
    with pytest.raises(shared.Damaged):
        orders_diagnostic._completed(json.loads(path.read_bytes()))
    for _look in range(2):
        [row] = _orders(season)[0]
        assert (row["state"], row["problem"]) == ("damaged", "day_orders_invalid")
    assert len(reads) == 1


# -- changes -------------------------------------------------------------------------------


def test_a_change_of_the_content_is_seen_at_once_even_with_the_same_size_and_mtime(season, reads):
    path = _day(season)
    assert _books(season)[0]["gross_exposure"] == 20.0
    before = path.stat()
    _overwrite(path, _sealed(season, season.days[0], size=3.0))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
    )
    assert _books(season)[0]["gross_exposure"] == 30.0
    assert len(reads) == 2


def test_a_change_of_the_size_or_only_of_the_mtime_is_seen(season, reads):
    path = _day(season)
    _record(season, path)
    os.utime(path, ns=(1, 1))
    _record(season, path)
    assert len(reads) == 2
    path.write_bytes(_sealed(season, season.days[0], size=300.0))
    assert _books(season)[0]["gross_exposure"] == 3000.0
    assert len(reads) == 3


def test_a_replaced_or_deleted_file_is_not_served(season, reads):
    path = _day(season)
    _both(season)
    new = path.with_name("new")
    new.write_bytes(_sealed(season, season.days[0], size=3.0))
    new.rename(path)
    assert _books(season)[0]["gross_exposure"] == 30.0
    path.unlink()
    with pytest.raises(shared.Damaged) as refused:
        _record(season, path)
    assert refused.value.problem == "day_file_unreadable"
    assert [row["state"] for row in _books(season)] == ["no_paper_days"]
    assert [row["state"] for row in _orders(season)[0]] == ["no_paper_days"]


def test_a_newer_day_is_picked_up(season, reads):
    _day(season)
    _both(season)
    _day(season, season.days[1], size=3.0)
    [book], ([row], _left) = _both(season)
    assert (book["session"], book["gross_exposure"]) == (season.days[1], 30.0)
    assert (row["paper_days"], row["last_session"]) == (2, season.days[1])
    assert len(reads) == 2  # the older day was not read again


def test_the_same_name_in_another_folder_is_another_file(season, reads):
    other = season.contestant("B", {**SETTINGS, "seed": 2})
    path = _day(season)
    _day(season, contestant=other, size=3.0)
    for _look in range(2):
        assert [book["gross_exposure"] for book in _books(season)] == [20.0, 30.0]
    assert len(reads) == 2
    # Even one and the same file counts as another one there.
    away = path.parent.parent / "away"
    away.mkdir()
    os.link(path, away / path.name)
    _record(season, path)
    made = len(reads)
    _record(season, away / path.name)
    assert len(reads) == made + 1


# -- bounds --------------------------------------------------------------------------------


def test_the_least_recently_used_files_go_first(season, reads, monkeypatch):
    monkeypatch.setattr(shared, "MAX_CACHED_DAYS", 2)
    first, second, third = (_day(season, day) for day in season.days[:3])
    _record(season, first)
    _record(season, second)
    _record(season, first)
    _record(season, third)  # the second goes
    assert (len(reads), shared.day_cache_size()[0]) == (3, 2)
    _record(season, first)
    assert len(reads) == 3
    _record(season, second)
    assert (len(reads), shared.day_cache_size()[0]) == (4, 2)


def test_the_bytes_that_are_kept_are_bounded(season, reads, monkeypatch):
    paths = [_day(season, day) for day in season.days[:4]]
    _record(season, paths[0])
    _files, size = shared.day_cache_size()  # of one record; all are as large
    shared.clear_day_cache()
    reads.clear()
    monkeypatch.setattr(shared, "MAX_CACHED_BYTES", 2 * size + 1)
    for path in paths:
        _record(season, path)
        files, kept = shared.day_cache_size()
        assert files <= 2 and kept == files * size
    large = _day(season, season.days[4], pad="x" * 2 * size)
    _record(season, large)  # too large to be kept, and nothing goes for it
    assert shared.day_cache_size() == (2, 2 * size)
    _record(season, paths[3])
    assert len(reads) == 5


def test_many_days_with_large_forecasts_stay_in_memory(season, reads, monkeypatch):
    paths = [_with_forecasts(season, day) for day in season.days]
    files = sum(path.stat().st_size for path in paths)
    monkeypatch.setattr(shared, "MAX_CACHED_BYTES", files // 10)
    first = _both(season)
    assert _both(season) == first
    assert len(reads) == len(paths) == shared.day_cache_size()[0]
    assert shared.day_cache_size()[1] <= files // 10


def test_a_record_that_is_large_without_its_forecasts_is_not_kept(season, reads, monkeypatch):
    small, large = _day(season), _day(season, season.days[1], pad="x" * 5000)
    monkeypatch.setattr(shared, "MAX_CACHED_RECORD_BYTES", 5000)
    _record(season, small)
    kept = shared.day_cache_size()
    assert _record(season, large) == _record(season, large)
    assert shared.day_cache_size() == kept and kept[0] == 1
    assert len(reads) == 3


def test_a_lower_limit_of_a_file_holds_for_a_kept_one(season, monkeypatch):
    path = _day(season)
    _record(season, path)
    monkeypatch.setattr(shared, "MAX_DAY_BYTES", 100)
    with pytest.raises(shared.Damaged) as refused:
        _record(season, path)
    assert refused.value.problem == "day_file_too_large"


# -- the same answers ----------------------------------------------------------------------


@pytest.mark.parametrize("path", [EXPOSURE_PATH, ORDER_HEALTH_PATH])
def test_owner_and_agent_get_the_same_answers_cold_and_warm(tmp_path, trading, season, reads, path):
    day = _day(season)
    _given_up(season, season.days[1])
    digest = json.loads(day.read_bytes())["record_digest"]
    env, client = _instance(tmp_path)
    callers = {"owner": _owner(env), "agent": _agent(env)}

    def ask(who):
        answer = client.get(path, headers=callers[who])
        assert answer.status_code == 200, answer.text
        body = answer.json()
        del body["generated_at"]
        return body

    cold = {}
    for who in callers:
        shared.clear_day_cache()
        cold[who] = ask(who)
    made = len(reads)
    for who in ("agent", "owner", "agent"):  # warmed by the owner, and then by the agent
        assert ask(who) == cold[who]
    assert len(reads) == made
    assert digest in json.dumps(cold["owner"])
    assert digest not in json.dumps(cold["agent"]) and REASON not in json.dumps(cold["agent"])


def _link(path):
    away = path.with_name("away")
    path.rename(away)
    path.symlink_to(away)


@pytest.mark.parametrize(
    ("spoil", "problem"),
    [
        (lambda path: path.write_bytes(path.read_bytes() + b" "), "day_record_damaged"),
        (lambda path: path.write_bytes(b""), "day_record_damaged"),
        (_link, "day_file_unreadable"),
        (lambda path: (path.unlink(), os.mkfifo(path)), "day_file_unreadable"),
        (lambda path: (path.unlink(), path.mkdir()), "day_file_unreadable"),
    ],
)
def test_a_spoiled_file_is_the_same_problem_cold_and_warm(season, spoil, problem):
    path = _day(season)
    _both(season)
    spoil(path)
    warm = _both(season)
    again = _both(season)
    assert warm == again == _cold(season)
    [book], ([row], _left) = warm
    assert (book["problem"], row["problem"]) == (problem, problem)
    assert shared.day_cache_size()[0] == 0  # a failure is not kept


@pytest.mark.parametrize("change", [-9, 9])
def test_a_file_of_another_size_than_allowed_is_refused_cold_and_warm(season, change):
    path = _day(season)
    size = path.stat().st_size
    for warm in (False, True):
        if warm:
            _record(season, path, size=size)
            assert shared.day_cache_size()[0] == 1
        with pytest.raises(shared.Damaged) as refused:
            _record(season, path, size=size + change)
        assert refused.value.problem == "day_file_unreadable"


def test_a_file_that_changes_while_it_is_read_is_not_kept(season, monkeypatch):
    path = _day(season)
    other = _sealed(season, season.days[0], size=3.0)
    read = shared._read_bytes

    def read_bytes(file, limit):
        content = read(file, limit)
        _overwrite(path, other)
        return content

    with monkeypatch.context() as patched:
        patched.setattr(shared, "_read_bytes", read_bytes)
        assert _record(season, path)["book_after"]["positions"] == {"N01": 2.0}
    assert shared.day_cache_size() == (0, 0)
    assert _record(season, path)["book_after"]["positions"] == {"N01": 3.0}


def test_a_slow_read_does_not_settle_a_file_that_changes_meanwhile(season, monkeypatch):
    path = _day(season)
    other = _sealed(season, season.days[0], size=3.0)
    assert len(other) == path.stat().st_size
    now = path.stat().st_ctime_ns
    identity, read = shared._identity, shared._read_bytes

    def same_step(folder, name, file):
        """As if the file system's clock had not moved on between the two writes."""
        found = identity(folder, name, file)
        return tuple(part for part in found if part not in (file.st_mtime_ns, file.st_ctime_ns))

    def slow_read(file, limit):
        nonlocal now
        content = read(file, limit)
        path.write_bytes(other)
        now = path.stat().st_ctime_ns + 2 * shared.SETTLED_NS
        return content

    monkeypatch.setattr(shared, "_identity", same_step)
    monkeypatch.setattr(shared.time, "time_ns", lambda: now)
    with monkeypatch.context() as patched:
        patched.setattr(shared, "_read_bytes", slow_read)
        assert _record(season, path)["book_after"]["positions"] == {"N01": 2.0}
    assert shared.day_cache_size() == (0, 0)
    assert _record(season, path)["book_after"]["positions"] == {"N01": 3.0}


def test_the_budget_leaves_out_the_same_files_cold_and_warm(season, reads):
    everyone = [season.a, season.contestant("B", {**SETTINGS, "seed": 2})]
    for day in season.days[:4]:
        for contestant in everyone:
            path = _day(season, day, contestant=contestant)
    size = path.stat().st_size
    for files in range(9):
        budget = files * size + size // 2
        shared.clear_day_cache()
        cold = _orders(season, budget=budget)
        made = len(reads)
        assert _orders(season, budget=budget) == cold
        assert len(reads) == made
        _orders(season)  # everything is kept, also what the budget has no room for
        assert _orders(season, budget=budget) == cold
        assert cold[1] == size // 2
        assert sum(row["paper_days"] or 0 for row in cold[0]) == files
    assert cold[0][0]["paper_days_truncated"] is False


# -- threads -------------------------------------------------------------------------------


def test_threads_can_read_at_once(season, monkeypatch):
    monkeypatch.setattr(shared, "MAX_CACHED_DAYS", 3)
    sizes = {day: float(index + 1) for index, day in enumerate(season.days[:6])}
    paths = [_day(season, day, size=size) for day, size in sizes.items()]
    start = threading.Barrier(4)

    def work(offset):
        start.wait(timeout=30)
        for turn in range(60):
            path = paths[(turn * (offset + 1)) % len(paths)]
            record = _record(season, path)
            assert record["book_after"]["positions"] == {"N01": sizes[record["session"]]}
            record.clear()
            assert shared.day_cache_size()[0] <= 3

    with ThreadPoolExecutor(4) as pool:
        for done in [pool.submit(work, offset) for offset in range(4)]:
            done.result()
    files, size = shared.day_cache_size()
    assert files == 3 and size == sum(kept.cost for kept in shared._day_cache._kept.values())
