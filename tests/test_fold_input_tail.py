"""A fold's test input and the vendor's end-of-day stamp (fold-cut honesty).

A purged walk-forward fold's ``test_inputs`` may be available up to its test end: the next
midnight UTC after its last test day key. The archive connector stamps a daily bar's raw
prices at 20:00 New York on the trading day. In daylight time that is exactly the test end;
in standard time it is one hour later, so an honest cut at a December fold's test end lacks
the last test session's bar, and a cut that holds it is refused.

Synthetic placeholder symbol, dates and numbers only.
"""

from __future__ import annotations

import json

import pytest
from campaign_runner_harness import World
from tessera_trading_historicaldata import HistoricalDataArchiveConnector
from tessera_trading_historicaldata.hdnet import DAY_COLUMNS, opaque_lifecycle_id
from test_availability_inputs import _db, _fold_lock, _test_input_spec
from test_campaign_code_receipts import _grants_to
from test_trading_historicaldata import (
    Clock,
    _csv,
    _day,
    _library,
    _run,
)

from tessera_control.availability import (
    AS_OF_AFTER_FOLD_TEST_END,
    AS_OF_AFTER_FOLD_TRAIN_END,
    AS_OF_AFTER_SEALED_WINDOW_START,
    TEST_INPUT_FEEDS_FOLD,
    TEST_INPUT_SNAPSHOT_NOT_BARE_CUT,
    AvailabilityRefused,
    check_spec_availability,
)
from tessera_control.dated_rows import CUT_MANIFEST, CUT_ROWS, DatedRowLog, write_cut
from tessera_control.fold_input_tail import label_limit, policy_tail_days
from tessera_control.split_policy import purged_walk_forward, verify_policy_partitions

# The archive writes a per-security file to its opaque lifecycle entity (connector v3), named
# after the file's symbol and first row date.
SYNA = "SYNA"
DOWNLOADED = "2027-03-01T12:00:00Z"


@pytest.fixture
def env(tmp_path):
    world = World(tmp_path)
    _grants_to(world)
    return world.env


def _bar(day):
    return _day(day, "10.0", "11.0", "9.5", "10.5", "100")


def _ingested(tmp_path, days) -> DatedRowLog:
    by_symbol = {"SYNA_day.csv": _csv(DAY_COLUMNS, [_bar(day) for day in days])}
    connector = HistoricalDataArchiveConnector(local_root=_library(tmp_path, by_symbol=by_symbol))
    report, log, _ = _run(
        connector,
        {"paths": ["day_by_symbol/SYNA_day.csv"]},
        tmp_path,
        clock=Clock(DOWNLOADED),
    )
    assert report.status == "appended", report.error
    return log


def _cut(tmp_path, log, as_of, name, event_bound=None):
    write_cut(log, tmp_path / name, as_of=as_of, event_bound=event_bound)
    return {
        CUT_MANIFEST: (tmp_path / name / CUT_MANIFEST).read_bytes(),
        CUT_ROWS: (tmp_path / name / CUT_ROWS).read_bytes(),
    }


def _closes(log, as_of, first_day):
    entity = opaque_lifecycle_id(SYNA, first_day)
    return {
        view.row.event_time[:10]
        for view in log.as_of(as_of)
        if view.row.entity == entity and view.row.field == "close"
    }


def _fold_db(env, files, *, test_start, test_last, train_last):
    connection = _db(env, locks=[_fold_lock(train_last, test_start, test_last)])
    connection.executemany(
        "INSERT INTO snapshot_files VALUES ('snap_test_cut', ?, ?)", list(files.items())
    )
    return connection


def test_last_test_session_bar_is_refused_at_a_standard_time_fold_end(env, tmp_path):
    """Without a plan-declared tail (see ``test_tail_admits_an_event_bounded_test_input``).

    December (standard time): the last test session's close is known at 01:00Z on the next
    day, one hour after the fold's test end. A cut at the test end lacks that bar, and the
    earliest cut that holds it is refused with ``as_of_after_fold_test_end``. June (daylight
    time): the close is known exactly at the test end, so the cut holds it and is admitted."""
    spec = _test_input_spec(env).model_copy(update={"as_of": "2027-02-01T00:00:00Z"})

    december = _ingested(tmp_path / "dec", ["2026-12-29", "2026-12-30", "2026-12-31"])
    test_end, holds_bar = "2027-01-01T00:00:00Z", "2027-01-01T01:00:00Z"
    assert _closes(december, test_end, "2026-12-29") == {"2026-12-29", "2026-12-30"}
    assert _closes(december, holds_bar, "2026-12-29") == {"2026-12-29", "2026-12-30", "2026-12-31"}
    folds = {"test_start": "2026-12-29", "test_last": "2026-12-31", "train_last": "2026-12-24"}
    # The cut at the test end is admitted but is missing the last test session's bar.
    at_end = _fold_db(env, _cut(tmp_path, december, test_end, "dec_end"), **folds)
    check_spec_availability(at_end, spec)
    # Without a declared tail the cut that holds the bar is refused.
    with_bar = _fold_db(env, _cut(tmp_path, december, holds_bar, "dec_bar"), **folds)
    with pytest.raises(AvailabilityRefused) as caught:
        check_spec_availability(with_bar, spec)
    assert caught.value.code == AS_OF_AFTER_FOLD_TEST_END
    assert test_end in str(caught.value)

    june = _ingested(tmp_path / "jun", ["2026-06-26", "2026-06-29", "2026-06-30"])
    june_end = "2026-07-01T00:00:00Z"
    assert _closes(june, june_end, "2026-06-26") == {"2026-06-26", "2026-06-29", "2026-06-30"}
    folds = {"test_start": "2026-06-26", "test_last": "2026-06-30", "train_last": "2026-06-19"}
    check_spec_availability(_fold_db(env, _cut(tmp_path, june, june_end, "jun_end"), **folds), spec)


# A plan-declared test-input tail (docs/decisions/0348-event-bounded-cuts-and-test-input-tail.md).

CALENDAR = [
    "2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18",
    "2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24",
    "2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31",
    "2027-01-04", "2027-01-05", "2027-01-06",
]  # fmt: skip
DEC_DAYS = ["2026-12-29", "2026-12-30", "2026-12-31", "2027-01-04", "2027-01-05"]
HOLDS_BAR = "2027-01-01T01:00:00Z"
SPEC_AS_OF = "2027-02-01T00:00:00Z"


def _fold(tail=0):
    return purged_walk_forward(
        CALENDAR,
        test_start="2026-12-29",
        test_end="2026-12-31",
        embargo_sessions=1,
        label_horizon=1,
        test_input_tail_days=tail,
    )


def _lock_json(fold):
    return json.dumps({name: {"keys": part.keys} for name, part in fold.partitions().items()})


def _tail_db(env, files, *, tail=30):
    connection = _db(env, locks=[("lock_fold1", _lock_json(_fold(tail)))])
    return _store_cut(connection, files)


def _store_cut(connection, files):
    """Store ``files`` as snapshot ``snap_test_cut``: its file rows and a ``source_snapshots``
    manifest listing them, as a real store records both."""
    connection.executemany(
        "INSERT INTO snapshot_files VALUES ('snap_test_cut', ?, ?)", list(files.items())
    )
    return _with_snapshot_manifest(connection, list(files))


def _declare(monkeypatch, tail=30, horizon=1, *, hook=None):
    """The module's split_policy hook (the plan) declares ``tail`` (None: no tail) and
    ``horizon``; core reads these from the hook, not from the lock."""
    from types import SimpleNamespace

    import tessera_control.research_module_state as research_module_state
    import tessera_control.research_modules as research_modules

    def split_policy(config, resolve):
        policy = {"kind": "purged_walk_forward", "label_horizon_sessions": horizon}
        if tail:
            policy["test_input_tail_days"] = str(tail)
        return policy

    target = SimpleNamespace(split_policy=hook or split_policy)
    monkeypatch.setattr(
        research_modules, "get_module", lambda module_id: SimpleNamespace(target=target)
    )
    monkeypatch.setattr(
        research_module_state,
        "enabled_rows",
        lambda connection: [{"module_id": "tessera.trading", "enabled": True, "config": {}}],
    )


def _spec_for(env, *, declared=True):
    return _test_input_spec(env, declared=declared).model_copy(
        update={"as_of": SPEC_AS_OF, "module_id": "tessera.trading"}
    )


def test_tail_admits_an_event_bounded_test_input(env, monkeypatch, tmp_path):
    _declare(monkeypatch)
    december = _ingested(tmp_path, DEC_DAYS)
    files = _cut(tmp_path, december, HOLDS_BAR, "bounded", event_bound="2026-12-31")
    check_spec_availability(_tail_db(env, files), _spec_for(env))
    closes = {
        json.loads(line)["event_time"][:10]
        for line in files[CUT_ROWS].splitlines()
        if json.loads(line)["field"] == "close"
    }
    assert closes == {"2026-12-29", "2026-12-30", "2026-12-31"}
    # The same cut is refused when the plan declares no tail.
    with pytest.raises(AvailabilityRefused) as caught:
        check_spec_availability(_tail_db(env, files, tail=0), _spec_for(env))
    assert caught.value.code == AS_OF_AFTER_FOLD_TEST_END
    # And past test end + tail.
    late = _cut(tmp_path, december, "2027-02-01T00:00:00Z", "late", event_bound="2026-12-31")
    with pytest.raises(AvailabilityRefused) as caught:
        check_spec_availability(_tail_db(env, late, tail=30), _spec_for(env))
    assert caught.value.code == AS_OF_AFTER_FOLD_TEST_END


def test_tail_does_not_admit_a_plain_as_of_cut(env, monkeypatch, tmp_path):
    _declare(monkeypatch)
    files = _cut(tmp_path, _ingested(tmp_path, DEC_DAYS), HOLDS_BAR, "plain")
    with pytest.raises(AvailabilityRefused) as caught:
        check_spec_availability(_tail_db(env, files), _spec_for(env))
    assert caught.value.code == AS_OF_AFTER_FOLD_TEST_END
    assert "2027-01-01T00:00:00Z" in str(caught.value)


def test_bound_past_last_test_key_plus_horizon_is_refused(env, monkeypatch, tmp_path):
    _declare(monkeypatch)
    # Label horizon 1: the limit is the next session after 2026-12-31, 2027-01-04.
    assert label_limit(_fold().test, _fold().embargo, 1).date().isoformat() == "2027-01-04"
    december = _ingested(tmp_path, DEC_DAYS)
    at_limit = _cut(tmp_path, december, HOLDS_BAR, "at_limit", event_bound="2027-01-04")
    check_spec_availability(_tail_db(env, at_limit), _spec_for(env))
    past = _cut(tmp_path, december, HOLDS_BAR, "past", event_bound="2027-01-05")
    with pytest.raises(AvailabilityRefused) as caught:
        check_spec_availability(_tail_db(env, past), _spec_for(env))
    assert caught.value.code == AS_OF_AFTER_FOLD_TEST_END
    assert "label limit" in str(caught.value)


def test_training_inputs_keep_their_training_end_cap(env, monkeypatch, tmp_path):
    _declare(monkeypatch)
    files = _cut(tmp_path, _ingested(tmp_path, DEC_DAYS), HOLDS_BAR, "b", event_bound="2026-12-31")
    with pytest.raises(AvailabilityRefused) as caught:
        check_spec_availability(_tail_db(env, files), _spec_for(env, declared=False))
    assert caught.value.code == AS_OF_AFTER_FOLD_TRAIN_END


# The sealed-window ceiling in a strict campaign. The module's plan (its split_policy hook)
# declares the same tail as the fold lock. The sealed window starts the day after
# the last test day, so the cut that holds the last bar is available after its start.

STRICT_AS_OF = "2027-01-02T00:00:00Z"


def _strict_tail_check(
    env, monkeypatch, files, *, tail=30, declared=True, as_of=STRICT_AS_OF, plan_tail="lock"
):
    plan_tail = tail if plan_tail == "lock" else plan_tail
    from test_availability_inputs import PINNED, STRICT, _bind_plan

    policy = {"test_years": [2026], "holdout_window": ("2027-01-01", "2027-12-31")}
    _bind_plan(monkeypatch, lambda connection, module_id: policy)
    _declare(monkeypatch, plan_tail)
    spec = _test_input_spec(env, declared=declared).model_copy(update={**PINNED, "as_of": as_of})
    check_spec_availability(_tail_db(env, files, tail=tail), spec, STRICT)


def _sealed_refusal(env, monkeypatch, files, **kwargs):
    with pytest.raises(AvailabilityRefused) as caught:
        _strict_tail_check(env, monkeypatch, files, **kwargs)
    assert caught.value.code == AS_OF_AFTER_SEALED_WINDOW_START
    return str(caught.value)


def test_last_fold_cut_bounded_before_the_sealed_window_is_admitted_past_its_start(
    env, monkeypatch, tmp_path
):
    files = _cut(tmp_path, _ingested(tmp_path, DEC_DAYS), HOLDS_BAR, "b", event_bound="2026-12-31")
    _strict_tail_check(env, monkeypatch, files)
    # as_of may reach sealed start + tail, not past it.
    _strict_tail_check(env, monkeypatch, files, as_of="2027-01-31T00:00:00Z")
    assert "sealed window" in _sealed_refusal(env, monkeypatch, files, as_of="2027-01-31T00:00:01Z")


def test_last_fold_bound_inside_the_sealed_window_is_refused(env, monkeypatch, tmp_path):
    """The sealed-window ceiling applies to the event bound (within the label limit)."""
    files = _cut(tmp_path, _ingested(tmp_path, DEC_DAYS), HOLDS_BAR, "b", event_bound="2027-01-04")
    assert "reaches the sealed window" in _sealed_refusal(env, monkeypatch, files)


def test_plain_cut_past_the_sealed_start_is_refused_even_with_a_tail(env, monkeypatch, tmp_path):
    files = _cut(tmp_path, _ingested(tmp_path, DEC_DAYS), HOLDS_BAR, "plain")
    assert "only an admitted event-bounded test input" in _sealed_refusal(env, monkeypatch, files)


def test_training_input_past_the_sealed_start_is_refused(env, monkeypatch, tmp_path):
    files = _cut(tmp_path, _ingested(tmp_path, DEC_DAYS), HOLDS_BAR, "b", event_bound="2026-12-31")
    _sealed_refusal(env, monkeypatch, files, declared=False)


def test_plan_without_a_tail_keeps_the_sealed_start_ceiling(env, monkeypatch, tmp_path):
    files = _cut(tmp_path, _ingested(tmp_path, DEC_DAYS), HOLDS_BAR, "b", event_bound="2026-12-31")
    detail = _sealed_refusal(env, monkeypatch, files, tail=0)
    assert detail == (
        f"as_of_after_sealed_window_start: as_of {STRICT_AS_OF} is after the sealed "
        "window's first day 2027-01-01"
    )


def test_plan_without_a_tail_keeps_its_digest_and_behaviour():
    plain, zero = _fold().partitions(), _fold(0).partitions()
    assert plain == zero
    assert [key.split("=")[0] for key in plain["policy"].keys] == [
        "embargo_sessions", "key", "kind", "label_horizon", "test_end", "test_start",
    ]  # fmt: skip
    assert verify_policy_partitions(plain, CALENDAR) == _fold()
    tailed = _fold(30).partitions()
    assert "test_input_tail_days=30" in tailed["policy"].keys
    assert verify_policy_partitions(tailed, CALENDAR).test_input_tail_days == 30
    # A recorded zero is not what the policy builds: refused rather than read as no tail.
    forged = dict(plain)
    forged["policy"] = {"keys": sorted([*plain["policy"].keys, "test_input_tail_days=0"])}
    with pytest.raises(ValueError):
        verify_policy_partitions(forged, CALENDAR)
    assert policy_tail_days({}) is None
    for bad in ("0", "-1", "07", "x", ""):
        with pytest.raises(ValueError):
            policy_tail_days({"test_input_tail_days": bad})


def test_malformed_tail_on_a_lock_refuses_closed(env, monkeypatch, tmp_path):
    _declare(monkeypatch)
    files = _cut(tmp_path, _ingested(tmp_path, DEC_DAYS), HOLDS_BAR, "b", event_bound="2026-12-31")
    lock = json.loads(_lock_json(_fold(30)))
    lock["policy"]["keys"] = [
        "test_input_tail_days=soon" if key.startswith("test_input_tail_days=") else key
        for key in lock["policy"]["keys"]
    ]
    connection = _store_cut(_db(env, locks=[("lock_fold1", json.dumps(lock))]), files)
    with pytest.raises(AvailabilityRefused) as caught:
        check_spec_availability(connection, _spec_for(env))
    assert caught.value.code == AS_OF_AFTER_FOLD_TEST_END


def test_test_input_stage_still_cannot_feed_a_fold_stage(env):
    from test_availability_inputs import _as_spec, _fold_with_test_cut, _second_fold, _two_fold_db

    spec = _as_spec(_fold_with_test_cut(env), _second_fold(env, "s2", "s1"))
    with pytest.raises(AvailabilityRefused) as caught:
        check_spec_availability(_two_fold_db(env), spec)
    assert caught.value.code == TEST_INPUT_FEEDS_FOLD


# The tail is bound to the plan (its split_policy hook), never granted by a lock alone.


def _bounded(tmp_path, bound="2026-12-31"):
    return _cut(tmp_path, _ingested(tmp_path, DEC_DAYS), HOLDS_BAR, "b", event_bound=bound)


def _refused(env, files, code=AS_OF_AFTER_FOLD_TEST_END, *, tail=30):
    with pytest.raises(AvailabilityRefused) as caught:
        check_spec_availability(_tail_db(env, files, tail=tail), _spec_for(env))
    assert caught.value.code == code
    return str(caught.value)


def test_a_lock_tail_the_plan_does_not_declare_is_ignored(env, monkeypatch, tmp_path):
    files = _bounded(tmp_path)
    _declare(monkeypatch, None)
    assert "after the fold's test end" in _refused(env, files)
    # In a strict campaign the sealed ceiling stays at the sealed start.
    detail = _sealed_refusal(env, monkeypatch, files, plan_tail=None)
    assert detail == (
        f"as_of_after_sealed_window_start: as_of {STRICT_AS_OF} is after the sealed "
        "window's first day 2027-01-01"
    )


def test_a_lock_tail_that_differs_from_the_plan_gets_no_tail(env, monkeypatch, tmp_path):
    files = _bounded(tmp_path)
    _declare(monkeypatch, 31)
    assert "after the fold's test end" in _refused(env, files, tail=30)
    _declare(monkeypatch, 30)
    check_spec_availability(_tail_db(env, files, tail=30), _spec_for(env))


def test_a_plan_that_cannot_be_read_grants_no_tail(env, monkeypatch, tmp_path):
    def broken(config, resolve):
        raise RuntimeError("unreadable plan")

    files = _bounded(tmp_path)
    _declare(monkeypatch, hook=broken)
    _refused(env, files)
    # A spec that pins no module reads no plan, so the lock's tail is not honoured either.
    _declare(monkeypatch)
    with pytest.raises(AvailabilityRefused) as caught:
        check_spec_availability(
            _tail_db(env, files),
            _spec_for(env).model_copy(update={"module_id": None}),
        )
    assert caught.value.code == AS_OF_AFTER_FOLD_TEST_END


def test_the_label_limit_uses_the_plan_horizon_when_the_lock_is_larger(env, monkeypatch, tmp_path):
    wide = purged_walk_forward(
        CALENDAR,
        test_start="2026-12-29",
        test_end="2026-12-31",
        embargo_sessions=2,
        label_horizon=2,
        test_input_tail_days=30,
    )
    files = _bounded(tmp_path, "2027-01-05")  # the lock's second session, the plan's is 01-04
    connection = _store_cut(_db(env, locks=[("lock_fold1", _lock_json(wide))]), files)
    _declare(monkeypatch, 30, horizon=1)
    with pytest.raises(AvailabilityRefused) as caught:
        check_spec_availability(connection, _spec_for(env))
    assert caught.value.code == AS_OF_AFTER_FOLD_TEST_END
    assert "label limit" in str(caught.value)
    _declare(monkeypatch, 30, horizon=2)
    check_spec_availability(connection, _spec_for(env))


def test_instant_keys_fall_back_to_the_last_test_key():
    keys = ["2026-12-31T20:55:00Z", "2026-12-31T20:56:00Z"]
    assert label_limit(keys, [], 5).isoformat() == "2026-12-31T20:56:00+00:00"
    assert label_limit(["2026-12-31"], [], 2).date().isoformat() == "2027-01-02"


def test_a_tail_above_the_core_bound_is_refused(env, monkeypatch, tmp_path):
    files = _bounded(tmp_path)
    _declare(monkeypatch, 121)
    assert "exceeds 120" in _refused(env, files, tail=121)
    assert "sealed window" in _sealed_refusal(env, monkeypatch, files, tail=121)


# Only an event-bounded dated-rows cut can use the tail (review follow-up).


def test_tail_does_not_admit_an_artifact_test_input(env, monkeypatch, tmp_path):
    """A prior campaign's output, even one wrapping an event-bounded cut, is dated by its
    source campaign's as_of and gets no tail: it cannot be a declared test input, and as a
    plain input it keeps the training-end refusal."""
    from test_availability_inputs import _artifact, _gate, _snap, _source_json, _with_inputs

    _declare(monkeypatch)
    source = _source_json(env, _snap(env, "test_cut", "snap_test_cut"), as_of=HOLDS_BAR)
    connection = _db(
        env, campaigns=[("camp_src", source)], locks=[("lock_fold1", _lock_json(_fold(30)))]
    )
    _store_cut(connection, _bounded(tmp_path))
    artifact = _artifact("camp_src") | {"name": "test_cut"}
    gate = _gate(env)
    gate["gate_evidence"]["test_inputs"] = ["test_cut"]
    # It cannot be declared a test input at all: the spec names only snapshot inputs there.
    with pytest.raises(ValueError, match="test_inputs must name snapshot inputs"):
        _with_inputs(env, artifact, as_of=SPEC_AS_OF, **gate)
    # Undeclared, it keeps the training-end cap even though the plan declares a tail.
    spec = _with_inputs(env, artifact, as_of=SPEC_AS_OF, **_gate(env)).model_copy(
        update={"module_id": "tessera.trading"}
    )
    with pytest.raises(AvailabilityRefused) as caught:
        check_spec_availability(connection, spec)
    assert caught.value.code == AS_OF_AFTER_FOLD_TRAIN_END
    assert "test_cut" in str(caught.value)


def test_tail_refuses_a_log_export_carrying_an_event_bound(env, monkeypatch, tmp_path):
    from tessera_control.dated_rows import write_log_export

    _declare(monkeypatch)
    log = _ingested(tmp_path, ["2026-12-29", "2026-12-30", "2026-12-31"])
    write_log_export(log, tmp_path / "log")
    rows = (tmp_path / "log" / CUT_ROWS).read_bytes()
    manifest = json.loads((tmp_path / "log" / CUT_MANIFEST).read_bytes())
    assert manifest["kind"] == "log"
    # Without an event claim a log export is not event-bounded: today's refusal.
    spec = _spec_for(env).model_copy(update={"as_of": "2027-04-01T00:00:00Z"})
    plain = {CUT_MANIFEST: json.dumps(manifest).encode(), CUT_ROWS: rows}
    with pytest.raises(AvailabilityRefused) as caught:
        check_spec_availability(_tail_db(env, plain), spec)
    assert caught.value.code == AS_OF_AFTER_FOLD_TEST_END
    # A hand-added event claim does not make it one; it is refused outright.
    claim = json.loads(_bounded(tmp_path / "claim")[CUT_MANIFEST])
    claimed = manifest | {key: claim[key] for key in ("event_bound", "row_date_coverage")}
    with pytest.raises(AvailabilityRefused) as caught:
        check_spec_availability(
            _tail_db(env, {CUT_MANIFEST: json.dumps(claimed).encode(), CUT_ROWS: rows}), spec
        )
    assert "event" in str(caught.value)


# A tail admits only a bare cut: any other file in the snapshot has no event bound.
LATER_MANIFEST = json.dumps({"available_at": "2027-01-30T00:00:00Z"}).encode()


def _with_extra(files, **extra):
    return {**files, "dataset-manifest.json": LATER_MANIFEST, **extra}


def _not_bare(detail, extra):
    assert repr(extra) in detail
    assert f"holds only {CUT_MANIFEST} and {CUT_ROWS}" in detail


def test_a_cut_snapshot_carrying_another_file_is_not_admitted(env, monkeypatch, tmp_path):
    _declare(monkeypatch)
    files = _with_extra(_bounded(tmp_path), **{"next_year_prices.csv": b"date,close\n"})
    _not_bare(_refused(env, files, TEST_INPUT_SNAPSHOT_NOT_BARE_CUT), "dataset-manifest.json")


def test_an_unbounded_cut_carrying_another_file_keeps_the_fold_test_end_code(
    env, monkeypatch, tmp_path
):
    _declare(monkeypatch)
    plain = _cut(tmp_path, _ingested(tmp_path, DEC_DAYS), HOLDS_BAR, "plain")
    files = _with_extra(plain, **{"next_year_prices.csv": b"date,close\n"})
    detail = _refused(env, files)
    assert "holds only" not in detail
    assert "after the fold's test end" in detail


def test_a_plain_snapshot_without_cut_files_keeps_the_fold_test_end_code(
    env, monkeypatch, tmp_path
):
    _declare(monkeypatch)
    plain = {"dataset-manifest.json": LATER_MANIFEST, "prices.csv": b"date,close\n"}
    assert "after the fold's test end" in _refused(env, plain)


def test_a_strict_cut_snapshot_carrying_another_file_is_not_admitted(env, monkeypatch, tmp_path):
    bare = _bounded(tmp_path)
    files = _with_extra(bare, **{"sealed_window_rows.csv": b"date,close\n"})
    with pytest.raises(AvailabilityRefused) as caught:
        _strict_tail_check(env, monkeypatch, files, as_of="2027-01-31T00:00:00Z")
    assert caught.value.code == TEST_INPUT_SNAPSHOT_NOT_BARE_CUT
    _not_bare(str(caught.value), "dataset-manifest.json")
    # The bare cut alone is admitted at the same as_of.
    _strict_tail_check(env, monkeypatch, bare, as_of="2027-01-31T00:00:00Z")


def test_an_empty_bounded_cut_carrying_a_payload_is_not_admitted(env, monkeypatch, tmp_path):
    _declare(monkeypatch)
    log = _ingested(tmp_path, DEC_DAYS)
    files = _cut(tmp_path, log, "2027-01-30T00:00:00Z", "empty", event_bound="2000-01-01")
    assert files[CUT_ROWS] == b""
    detail = _refused(env, {**files, "payload.parquet": b"x"}, TEST_INPUT_SNAPSHOT_NOT_BARE_CUT)
    _not_bare(detail, "payload.parquet")


def _with_snapshot_manifest(connection, paths):
    entries = [{"relative_path": path} for path in paths]
    connection.execute("CREATE TABLE IF NOT EXISTS source_snapshots (id, manifest_json)")
    connection.execute("DELETE FROM source_snapshots WHERE id='snap_test_cut'")
    connection.execute(
        "INSERT INTO source_snapshots VALUES ('snap_test_cut', ?)",
        (json.dumps({"entries": entries}),),
    )
    return connection


def test_a_chunked_file_listed_only_in_the_snapshot_manifest_is_not_admitted(
    env, monkeypatch, tmp_path
):
    _declare(monkeypatch)
    files = _bounded(tmp_path)
    bare = _with_snapshot_manifest(_tail_db(env, files), [CUT_MANIFEST, CUT_ROWS])
    check_spec_availability(bare, _spec_for(env))
    extra = _with_snapshot_manifest(
        _tail_db(env, files), [CUT_MANIFEST, CUT_ROWS, "chunked/payload.bin"]
    )
    with pytest.raises(AvailabilityRefused) as caught:
        check_spec_availability(extra, _spec_for(env))
    assert caught.value.code == TEST_INPUT_SNAPSHOT_NOT_BARE_CUT
    _not_bare(str(caught.value), "chunked/payload.bin")


def _no_table(connection):
    connection.execute("DROP TABLE source_snapshots")


def _no_row(connection):
    connection.execute("DELETE FROM source_snapshots")


def _manifest(value):
    def edit(connection):
        connection.execute("UPDATE source_snapshots SET manifest_json=?", (json.dumps(value),))

    return edit


@pytest.mark.parametrize(
    "unreadable",
    [
        _no_table,
        _no_row,
        _manifest({"root": "x"}),
        _manifest({"entries": "dated-rows.json"}),
        _manifest({"entries": [{"relative_path": 7}]}),
    ],
    ids=["no-table", "no-row", "no-entries", "entries-not-a-list", "path-not-a-string"],
)
def test_snapshot_paths_fails_closed_without_a_readable_manifest(
    env, monkeypatch, tmp_path, unreadable
):
    """A snapshot whose manifest cannot be read is never treated as bare: the file rows alone
    could miss a chunked file that lives only in the manifest."""
    from tessera_control.availability import _snapshot_paths

    _declare(monkeypatch)
    connection = _tail_db(env, _bounded(tmp_path))
    assert _snapshot_paths(connection, "snap_test_cut") == {CUT_MANIFEST, CUT_ROWS}
    check_spec_availability(connection, _spec_for(env))
    unreadable(connection)
    assert _snapshot_paths(connection, "snap_test_cut") is None
    with pytest.raises(AvailabilityRefused) as caught:
        check_spec_availability(connection, _spec_for(env))
    assert caught.value.code == AS_OF_AFTER_FOLD_TEST_END


def test_snapshot_paths_reads_a_bare_cut_stored_through_the_snapshot_store(env, tmp_path):
    """A cut adopted through the real store has a manifest ``_snapshot_paths`` can read, and
    it names exactly the two cut files, so the fail-closed path is not taken in production."""
    from contextlib import closing

    from tessera_control.availability import _snapshot_paths
    from tessera_control.snapshots import SnapshotStore
    from tessera_control.store import _connect
    from tessera_control.workspace import capture_workspace, inventory_digest

    _bounded(tmp_path)
    capture = capture_workspace((tmp_path / "b").absolute())
    _, snapshot = SnapshotStore(env.state).adopt_snapshot(
        env.owner, env.project["id"], "adopt-bare-cut", inventory_digest(capture.inventory), capture
    )
    with closing(_connect(env.state / "tessera.sqlite3")) as connection:
        assert _snapshot_paths(connection, snapshot["id"]) == {CUT_MANIFEST, CUT_ROWS}
