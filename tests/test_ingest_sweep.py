"""Interrupted runs, unexpected failures, one ingest per connector, and connectors that declare
``material_attributes``. Synthetic rows only."""

from __future__ import annotations

import itertools
import json
import shutil
import sqlite3

import pytest
from test_research_data_api import (
    SECRET,
    KeyedConnector,
    _connectors,  # noqa: F401 - the autouse fixture that registers test.keyed
    _decide,
    _ingest,
    _post,
    _world,
)

from tessera_control import research_data_commands
from tessera_control.connector_kit import (
    Connector,
    Observation,
    RawCustody,
    RawPayload,
    ingest,
    replay_ingest,
)
from tessera_control.dated_rows import DatedRowLog, InvalidRow, NewObservation
from tessera_control.research_data_commands import (
    ResearchDataStore,
    _active,
    _ingest_log,
    _MaterialLog,
)

OLD = "2026-01-01T00:00:00Z"
_KEYS = itertools.count()  # every call its own idempotency key: the tests share one database


@pytest.fixture(scope="module")
def shared(tmp_path_factory):
    root = tmp_path_factory.mktemp("world")
    return root, *_world(root)


@pytest.fixture
def world(shared):
    """(env, client, owner) with no request, log or custody; making a new one is slow."""
    root, env, client, owner = shared
    _query(env, "DELETE FROM research_data_requests")
    shutil.rmtree(root / "data", ignore_errors=True)
    return env, client, owner


def _key():
    return f"k{next(_KEYS)}"


def _keyed(client, owner):
    return _ingest(client, owner, _key(), connector_id="test.keyed", request={"series": "a"}).json()


def _cut(client, owner):
    body = {"connector_id": "local.files", "as_of": "2026-01-03T00:00:00Z"}
    response = _post(client, "/data/cuts", body, owner, _key())
    assert response.status_code == 201, response.text
    return response.json()


def _run(client, owner, row):
    return _decide(client, f"/data/ingests/{row['id']}/run", row, owner, _key())


def _execute(client, owner, row):
    return _decide(client, f"/data/cuts/{row['id']}/execute", row, owner, _key())


def _query(env, sql, *values):
    database = sqlite3.connect(env.state / "tessera.sqlite3")
    try:
        with database:
            return database.execute(sql, values).fetchall()
    finally:
        database.close()


def _strand(env, row, started_at=OLD):
    _query(
        env,
        "UPDATE research_data_requests SET status='running', started_at=? WHERE id=?",
        started_at,
        row["id"],
    )
    return row["id"]


def _state(env, request_id):
    ((status, result),) = _query(
        env, "SELECT status, result_json FROM research_data_requests WHERE id=?", request_id
    )
    return status, None if result is None else json.loads(result)


def _swept_events(env):
    """The audited ids, of the requests this test made."""
    return [
        request_id
        for (request_id,) in _query(
            env,
            """SELECT r.id FROM operator_audit_events e JOIN research_data_requests r
               ON r.id=json_extract(e.payload_json, '$.request_id')
               WHERE e.event_type=? ORDER BY e.cursor""",
            "research_data.run_interrupted",
        )
    ]


# -- the sweep -----------------------------------------------------------------------------


def test_the_sweep_fails_an_old_running_request_and_audits_it(world):
    env, client, owner = world
    old = _strand(env, _keyed(client, owner))
    young = _strand(env, _keyed(client, owner), research_data_commands.utc_now())
    store = ResearchDataStore(env.state)
    assert store.sweep_interrupted_running() == [old]
    # No ``vendor_response_received``: the vendor may have answered.
    assert _state(env, old) == ("failed", {"status": "halted", "error": "interrupted"})
    assert _state(env, young) == ("running", None)
    assert _swept_events(env) == [old]
    assert store.sweep_interrupted_running() == []


def test_the_sweep_waits_while_control_state_is_held(world):
    env, client, owner = world
    old = _strand(env, _keyed(client, owner))
    store = ResearchDataStore(env.state)
    _query(env, "UPDATE control_recovery SET state='held_restore'")
    try:
        assert store.sweep_interrupted_running() == []
        assert _state(env, old)[0] == "running"
    finally:
        _query(env, "UPDATE control_recovery SET state='active'")
    assert store.sweep_interrupted_running() == [old]


@pytest.mark.parametrize("kind", ["ingest", "cut"])
def test_running_an_ingest_or_a_cut_sweeps_first(world, kind):
    env, client, owner = world
    old = _strand(env, _keyed(client, owner))
    if kind == "ingest":  # the same connector: the dead run does not block it
        done = _run(client, owner, _keyed(client, owner))
    else:
        done = _execute(client, owner, _cut(client, owner))
    assert done.json()["status"] == "succeeded", done.text
    assert _state(env, old)[1]["error"] == "interrupted"
    assert _swept_events(env) == [old]


def test_a_request_this_process_executes_is_never_swept(world):
    env, client, owner = world
    live = _strand(env, _keyed(client, owner))
    store = ResearchDataStore(env.state)
    with _active(live):
        assert store.sweep_interrupted_running() == []
        refused = _run(client, owner, _keyed(client, owner))
        assert refused.json()["detail"].startswith("ingest_already_running")
        assert _state(env, live) == ("running", None) and _swept_events(env) == []
    assert store.sweep_interrupted_running() == [live]


# -- unexpected failures -------------------------------------------------------------------


@pytest.mark.parametrize("error", [RuntimeError, TypeError, KeyError])
def test_an_unexpected_ingest_error_fails_the_request_without_its_secret(world, monkeypatch, error):
    env, client, owner = world

    def broken(*_args, **_options):
        raise error(f"lost {SECRET} " + "x" * 600)

    monkeypatch.setattr(research_data_commands, "ingest", broken)
    row = _keyed(client, owner)
    assert _run(client, owner, row).json()["status"] == "failed"
    status, result = _state(env, row["id"])
    assert status == "failed" and result["status"] == "halted"
    assert result["error"].startswith(error.__name__) and len(result["error"]) == 500
    assert SECRET not in result["error"] and "[redacted]" in result["error"]
    assert "vendor_response_received" not in result


def test_an_unexpected_cut_error_fails_the_request(world, monkeypatch):
    env, client, owner = world

    def broken(*_args, **_options):
        raise RuntimeError("x" * 600)

    monkeypatch.setattr(research_data_commands, "write_cut", broken)
    row = _cut(client, owner)
    assert _execute(client, owner, row).json()["status"] == "failed"
    status, result = _state(env, row["id"])
    assert status == "failed" and result["error"].startswith("RuntimeError: x")
    assert len(result["error"]) == 500


# -- one ingest per connector --------------------------------------------------------------


def test_a_second_ingest_of_a_running_connector_is_refused(world, monkeypatch):
    env, client, owner = world
    first, second = (_keyed(client, owner) for _ in range(2))
    other = _ingest(client, owner, _key()).json()
    during = []
    real = KeyedConnector.fetch

    def fetch(self, request, context):
        if not during:  # the first ingest is downloading now
            during.append(_run(client, owner, second))
            during.append(_run(client, owner, other))
        yield from real(self, request, context)

    monkeypatch.setattr(KeyedConnector, "fetch", fetch)
    assert _run(client, owner, first).json()["status"] == "succeeded"
    refused, allowed = during
    assert refused.status_code == 409
    assert refused.json()["detail"].startswith("ingest_already_running: test.keyed")
    assert allowed.json()["status"] == "succeeded"
    # The refusal left it proposed, so it runs once the first is done.
    assert _state(env, second["id"])[0] == "proposed"
    assert _run(client, owner, second).json()["status"] == "succeeded"


# -- material attributes -------------------------------------------------------------------


def _vendor(monkeypatch, provisional):
    def normalize(self, payload):
        yield Observation(
            entity="e1",
            field="x",
            event_time="2026-01-02T00:00:00Z",
            value=7,
            attributes=(("note", provisional + "!"), ("provisional", provisional)),
        )

    monkeypatch.setattr(KeyedConnector, "normalize", normalize)


@pytest.mark.parametrize("declared", [True, False])
def test_a_changed_material_attribute_is_a_new_release(world, monkeypatch, declared):
    env, client, owner = world
    if declared:
        monkeypatch.setattr(KeyedConnector, "material_attributes", ("provisional",), raising=False)
    results = []
    for provisional in ("true", "true", "false"):
        _vendor(monkeypatch, provisional)
        done = _run(client, owner, _keyed(client, owner)).json()
        assert done["status"] == "succeeded", done
        results.append(done["result"])
    counts = [(r["appended"], r["unchanged"], r["corrections"]) for r in results]
    assert counts == [(1, 0, 0), (0, 1, 0), (1, 0, 1) if declared else (0, 1, 0)]
    log = ResearchDataStore(env.state).storage().log("test.keyed")
    rows = list(log.rows())
    flags = [dict(row.attributes)["provisional"] for row in rows]
    assert flags == (["true", "false"] if declared else ["true"])
    assert [row.release for row in rows] == list(range(1, len(rows) + 1))
    assert all(row.value == 7 for row in rows)
    assert log.verify_log().log_entries == len(rows)


def test_an_attribute_that_is_not_declared_is_not_compared(world, monkeypatch):
    _env, client, owner = world
    monkeypatch.setattr(KeyedConnector, "material_attributes", ("grade",), raising=False)
    for provisional in ("true", "false"):
        _vendor(monkeypatch, provisional)
        done = _run(client, owner, _keyed(client, owner)).json()
    assert (done["result"]["appended"], done["result"]["unchanged"]) == (0, 1)


def test_a_malformed_declaration_fails_the_run(world, monkeypatch):
    _env, client, owner = world
    for names in ("provisional", ("source_known_at",)):
        monkeypatch.setattr(KeyedConnector, "material_attributes", names, raising=False)
        done = _run(client, owner, _keyed(client, owner)).json()
        assert done["status"] == "failed"
        assert done["result"]["vendor_response_received"] is False


def _obs(entity, value, known, provisional, **more):
    return NewObservation(
        entity=entity,
        field="x",
        event_time=OLD,
        known_at=known,
        source="test.keyed",
        payload_sha256="a" * 64,
        value=value,
        attributes=() if provisional is None else (("provisional", provisional),),
        **more,
    )


def _day(number):
    return f"2026-02-{number:02d}T00:00:00Z"


@pytest.fixture(params=[False, True], ids=["memory", "indexed"])
def logs(tmp_path, request):
    """A plain log and a material one of the same kind."""
    plain, wrapped = (
        DatedRowLog(tmp_path / f"{name}.jsonl", use_index=request.param) for name in "ab"
    )
    yield plain, _MaterialLog(wrapped, ("provisional",))
    plain.close()
    wrapped.close()


@pytest.mark.parametrize("late_arrival", ["restamp", "keep_source"])
def test_a_material_change_is_planned_as_a_value_change_would_be(logs, late_arrival):
    """The plain log gets the flag as its value; the material one gets it as an attribute."""
    plain, material = logs
    batches = [
        [("a", 1, "t"), ("b", 1, "t"), ("c", 1, "t")],
        [("a", 1, "f"), ("b", 5, "f"), ("c", 3, "t")],  # in place, later, unchanged
        [("a", 3, "t"), ("b", 3, "t"), ("d", 2, "f")],  # flipped back, late, new
        [("a", 3, "t"), ("b", 5, "f"), ("d", 2, "f")],  # all seen before
    ]
    for number, batch in enumerate(batches):
        options = {"recorded_at": _day(10 + number), "late_arrival": late_arrival}
        expected = plain.append(
            [_obs(e, flag, _day(day), None) for e, day, flag in batch], **options
        )
        got = material.append([_obs(e, 7, _day(day), flag) for e, day, flag in batch], **options)
        for name in ("unchanged", "corrections", "late_arrivals", "revised_in_place"):
            assert getattr(got, name) == getattr(expected, name), (number, name)
        assert [
            (row.key, row.release, row.known_at, dict(row.attributes)["provisional"])
            for row in got.appended
        ] == [(row.key, row.release, row.known_at, row.value) for row in expected.appended]
        assert all(type(row.value) is int and row.value == 7 for row in got.appended)
    assert not list(material.path.parent.glob("*material-plan*"))
    assert len(material) == len(plain) and material.verify_log().log_entries == len(plain)


def test_retractions_and_mixed_batches_keep_their_own_rows(logs):
    _plain, log = logs
    log.append(
        [_obs("a", None, _day(1), "t", retracted=True), _obs("b", 1, _day(1), "t")],
        recorded_at=_day(2),
    )
    done = log.append(
        [
            _obs("c", "new", _day(3), "t"),
            _obs("b", 1.0, _day(3), "t"),  # 1.0 is 1
            _obs("a", None, _day(3), "f", retracted=True),
        ],
        recorded_at=_day(4),
    )
    assert [(row.entity, row.value, row.retracted, row.release) for row in done.appended] == [
        ("a", None, True, 2),
        ("c", "new", False, 1),
    ]
    assert (done.unchanged, done.corrections) == (1, 1)


def test_a_bad_row_is_named_by_its_place_in_the_whole_batch(logs):
    _plain, log = logs
    log.append([_obs("a", 1, _day(1), "t")], recorded_at=_day(2))
    batch = [_obs("a", 1, _day(3), "f"), _obs("b", float("inf"), _day(3), "t")]
    with pytest.raises(InvalidRow, match="row 2 of 2"):
        log.append(batch, recorded_at=_day(4))
    assert len(log) == 1


class Flagged(Connector):
    connector_id = "test.flagged"
    connector_version = "1"
    licence_label = "synthetic"
    material_attributes = ("provisional",)

    def __init__(self, flag):
        self.flag = flag

    def fetch(self, request, context):
        yield RawPayload("flag:1", self.flag.encode(), context.now())

    def normalize(self, payload):
        flag = payload.content.decode()
        yield Observation(
            entity="e", field="x", event_time=OLD, value=7, attributes=(("provisional", flag),)
        )


def test_the_journal_matches_the_log_and_a_replay_adds_nothing(tmp_path):
    log = _ingest_log(Flagged, DatedRowLog(tmp_path / "rows.jsonl"))
    custody = RawCustody(tmp_path / "raw")
    first = ingest(Flagged("true"), {}, log=log, custody=custody)
    second = ingest(Flagged("false"), {}, log=log, custody=custody)
    assert (second.status, second.corrections) == ("appended", 1)
    journal = [json.loads(x) for x in next(tmp_path.rglob("ingest*.jsonl")).open()]
    started = [entry for entry in journal if entry["event"] == "started"]
    assert started[-1]["log_head_before"] == first.log_head
    assert started[-1]["log_head_after"] == second.log_head == log.head_digest
    for done in (first, second):
        replay = replay_ingest(Flagged(""), log=log, custody=custody, ingest_id=done.ingest_id)
        assert (replay.status, len(log)) == ("unchanged", 2), replay.error
