"""Event-bounded dated-rows cuts: an event-date upper bound separate from ``as_of``.

A cut's ``as_of`` bounds knowledge time; ``event_bound`` bounds the rows' event dates, so
``as_of`` can sit after a settlement tail without admitting rows dated after the bound.
Synthetic placeholder entities, dates and values only.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from tessera_control.dated_rows import (
    CUT_MANIFEST,
    CUT_ROWS,
    CutSource,
    DatedRowError,
    DatedRowLog,
    NewObservation,
    check_event_floor,
    cut_available_at,
    cut_event_coverage,
    cut_event_floor,
    write_cut,
)

PAYLOAD = "b" * 64
SOURCE = CutSource("local.files", "synthetic", "retrieved")


def _obs(event_time, known_at, value, *, field="close"):
    return NewObservation(
        entity="SYNA",
        field=field,
        event_time=event_time,
        known_at=known_at,
        source="local.files",
        payload_sha256=PAYLOAD,
        value=value,
    )


def _log(tmp_path, observations):
    log = DatedRowLog(tmp_path / "rows.jsonl")
    log.append(observations, recorded_at="2027-06-01T00:00:00Z")
    return log


def _closes(tmp_path):
    return _log(
        tmp_path,
        [
            _obs("2026-12-30T21:00:00Z", "2026-12-31T01:00:00Z", 1.0),
            _obs("2026-12-31T21:00:00Z", "2027-01-01T01:00:00Z", 2.0),
            _obs("2027-01-04T21:00:00Z", "2027-01-05T01:00:00Z", 3.0),
        ],
    )


def _read(directory):
    return (directory / CUT_MANIFEST).read_bytes(), (directory / CUT_ROWS).read_bytes()


def _event_times(rows):
    return [json.loads(line)["event_time"] for line in rows.splitlines()]


def test_rows_after_the_event_bound_are_excluded_whatever_as_of(tmp_path):
    log = _closes(tmp_path)
    for index, as_of in enumerate(("2027-01-02T00:00:00Z", "2027-06-01T00:00:00Z")):
        out = tmp_path / f"cut{index}"
        write_cut(log, out, as_of=as_of, event_bound="2026-12-31")
        manifest, rows = _read(out)
        assert _event_times(rows) == ["2026-12-30T21:00:00Z", "2026-12-31T21:00:00Z"]
        assert cut_available_at(manifest, rows) == as_of
    # An instant bound is inclusive at the instant.
    write_cut(
        log, tmp_path / "instant", as_of="2027-06-01T00:00:00Z", event_bound="2026-12-31T21:00:00Z"
    )
    assert _event_times(_read(tmp_path / "instant")[1])[-1] == "2026-12-31T21:00:00Z"
    # as_of still bounds knowledge time inside the bound.
    write_cut(log, tmp_path / "early", as_of="2027-01-01T00:00:00Z", event_bound="2026-12-31")
    assert _event_times(_read(tmp_path / "early")[1]) == ["2026-12-30T21:00:00Z"]


def test_split_event_inside_the_test_window_is_present_when_as_of_covers_its_settle_lag(tmp_path):
    log = _log(
        tmp_path,
        [
            # A split dated inside the window, settled 90 days later.
            _obs("2026-12-15T21:00:00Z", "2027-03-16T01:00:00Z", 2.0, field="split"),
            # A split dated after the window, already known: must stay out.
            _obs("2027-01-10T21:00:00Z", "2027-01-11T01:00:00Z", 3.0, field="split"),
        ],
    )
    write_cut(log, tmp_path / "short", as_of="2027-01-01T00:00:00Z", event_bound="2026-12-31")
    assert _event_times(_read(tmp_path / "short")[1]) == []
    write_cut(log, tmp_path / "settled", as_of="2027-03-17T00:00:00Z", event_bound="2026-12-31")
    manifest, rows = _read(tmp_path / "settled")
    assert _event_times(rows) == ["2026-12-15T21:00:00Z"]
    assert cut_available_at(manifest, rows) == "2027-03-17T00:00:00Z"


def test_cut_records_row_date_coverage(tmp_path):
    log = _closes(tmp_path)
    manifest = write_cut(
        log,
        tmp_path / "cut",
        as_of="2027-06-01T00:00:00Z",
        event_bound="2026-12-31",
        sources=[SOURCE],
    )
    window = {"first": "2026-12-30T21:00:00Z", "last": "2026-12-31T21:00:00Z", "rows": 2}
    assert manifest["event_bound"] == "2026-12-31"
    assert manifest["row_date_coverage"] == window | {"by_source": {"local.files": window}}
    raw, rows = _read(tmp_path / "cut")
    assert cut_event_coverage(raw) == ("2026-12-31", manifest["row_date_coverage"])
    # Without sources there is no per-source breakdown; an empty cut covers nothing.
    empty = write_cut(
        log, tmp_path / "empty", as_of="2027-06-01T00:00:00Z", event_bound="2020-01-01"
    )
    assert empty["row_date_coverage"] == {"first": None, "last": None, "rows": 0}
    assert cut_available_at(*_read(tmp_path / "empty")) == "2027-06-01T00:00:00Z"
    # A coverage claim that does not match the rows is refused, even with the digest intact.
    forged = json.loads(raw)
    forged["row_date_coverage"]["last"] = "2026-12-30T21:00:00Z"
    with pytest.raises(DatedRowError, match="row_date_coverage does not match"):
        cut_available_at(json.dumps(forged).encode(), rows)
    # A row smuggled past the bound is refused even with digest and count fixed up.
    later = log.as_of("2027-06-01T00:00:00Z")[-1].to_json()
    smuggled = rows + (json.dumps(later) + "\n").encode()
    forged = json.loads(raw) | {
        "rows_sha256": hashlib.sha256(smuggled).hexdigest(),
        "row_count": 3,
    }
    with pytest.raises(DatedRowError, match="dated after its event_bound"):
        cut_available_at(json.dumps(forged).encode(), smuggled)


@pytest.mark.parametrize(
    "bound",
    ["2026-13-01", "2026-12-31T25:00:00Z", "2026-12-31T21:00:00.5Z", "31/12/2026", "", 20261231],
)
def test_a_malformed_event_bound_is_refused(tmp_path, bound):
    log = _closes(tmp_path)
    with pytest.raises(DatedRowError, match="event_bound"):
        write_cut(log, tmp_path / "cut", as_of="2027-06-01T00:00:00Z", event_bound=bound)
    assert not (tmp_path / "cut").exists()
    write_cut(log, tmp_path / "good", as_of="2027-06-01T00:00:00Z", event_bound="2026-12-31")
    raw, rows = _read(tmp_path / "good")
    forged = json.loads(raw) | {"event_bound": bound}
    with pytest.raises(DatedRowError):
        cut_event_coverage(json.dumps(forged).encode())
    with pytest.raises(DatedRowError):
        cut_available_at(json.dumps(forged).encode(), rows)
    for broken in (
        {k: v for k, v in json.loads(raw).items() if k != "row_date_coverage"},
        json.loads(raw) | {"row_date_coverage": {"first": None, "last": None, "rows": -1}},
        json.loads(raw) | {"row_date_coverage": {"rows": 2}},
    ):
        with pytest.raises(DatedRowError):
            cut_event_coverage(json.dumps(broken).encode())


def test_a_cut_without_a_bound_keeps_its_manifest_and_rows(tmp_path):
    log = _closes(tmp_path)
    plain = write_cut(log, tmp_path / "plain", as_of="2027-01-02T00:00:00Z", sources=[SOURCE])
    assert "event_bound" not in plain and "row_date_coverage" not in plain
    raw, rows = _read(tmp_path / "plain")
    assert cut_event_coverage(raw) is None
    # A bound that excludes nothing changes only the two new manifest keys, never the rows.
    bounded = write_cut(
        log,
        tmp_path / "bounded",
        as_of="2027-01-02T00:00:00Z",
        sources=[SOURCE],
        event_bound="2027-12-31",
    )
    assert _read(tmp_path / "bounded")[1] == rows
    assert {
        k: v for k, v in bounded.items() if k not in ("event_bound", "row_date_coverage")
    } == plain
    assert set(plain) == {
        "version",
        "kind",
        "mode",
        "rows_path",
        "rows_sha256",
        "row_count",
        "known_through",
        "log_head",
        "log_entries",
        "sources",
        "licence_verification",
        "as_of",
    }
    canonical = json.dumps(plain, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    assert raw == (canonical + "\n").encode()


# -- the bound through the data command layer, the API and the MCP tool -------------------


@pytest.fixture
def data_world(tmp_path, monkeypatch):
    import test_research_data_api as api_tests

    from tessera_control import research_data_commands

    monkeypatch.setitem(
        research_data_commands.BUILTIN_CONNECTORS, "test.keyed", api_tests.KeyedConnector
    )
    monkeypatch.setattr(research_data_commands, "discover_connectors", lambda: ())
    env, client, owner = api_tests._world(tmp_path)
    (tmp_path / "files" / "day.csv").write_text(
        "entity,field,event_time,value\n"
        "s1,close,2026-01-02T21:00:00Z,10.5\n"
        "s1,close,2026-01-05T21:00:00Z,11.5\n"
    )
    row = api_tests._ingest(
        client, owner, "p1", window={"start": "2026-01-02", "end": "2026-01-05"}
    ).json()
    ran = api_tests._decide(client, f"/data/ingests/{row['id']}/run", row, owner, "r1").json()
    assert ran["status"] == "succeeded", ran
    return env, client, owner, api_tests


def _execute(client, owner, api_tests, body, key):
    proposed = api_tests._post(client, "/data/cuts", body, owner, "c" + key)
    assert proposed.status_code == 201, proposed.text
    cut = proposed.json()
    path = f"/data/cuts/{cut['id']}/execute"
    return cut, api_tests._decide(client, path, cut, owner, "x" + key).json()


def test_execute_cut_with_an_event_bound_reports_bound_and_coverage(data_world):
    _env, client, owner, api_tests = data_world
    body = {"connector_id": "local.files", "as_of": "2099-01-01T00:00:00Z"}
    cut, executed = _execute(client, owner, api_tests, body | {"event_bound": "2026-01-03"}, "1")
    assert cut["request"]["event_bound"] == "2026-01-03"
    assert executed["status"] == "succeeded", executed
    result = executed["result"]
    assert result["event_bound"] == "2026-01-03"
    assert result["row_date_coverage"] == {
        "first": "2026-01-02T21:00:00Z",
        "last": "2026-01-02T21:00:00Z",
        "rows": 1,
        "by_source": {
            "local.files": {
                "first": "2026-01-02T21:00:00Z",
                "last": "2026-01-02T21:00:00Z",
                "rows": 1,
            }
        },
    }
    assert result["manifest"]["row_count"] == 1
    assert result["available_at"] == "2099-01-01T00:00:00Z"
    # Without the bound the request and result keep their old shape.
    plain_cut, plain = _execute(client, owner, api_tests, body, "2")
    assert "event_bound" not in plain_cut["request"]
    assert plain["status"] == "succeeded", plain
    assert set(plain["result"]) == {"manifest", "available_at"}
    assert "event_bound" not in plain["result"]["manifest"]
    assert plain["result"]["manifest"]["row_count"] == 2


@pytest.mark.parametrize(
    "bound", ["2026-02-30", "2026-01-03T21:00:00", "2026-01-03 21:00:00Z", "", "yesterday"]
)
def test_a_malformed_event_bound_is_refused_at_proposal(data_world, bound):
    _env, client, owner, api_tests = data_world
    body = {"connector_id": "local.files", "as_of": "2099-01-01T00:00:00Z", "event_bound": bound}
    response = api_tests._post(client, "/data/cuts", body, owner, "bad")
    assert response.status_code == 422, response.text


def test_a_log_export_takes_no_event_bound(data_world):
    _env, client, owner, api_tests = data_world
    body = {"connector_id": "local.files", "kind": "log_export", "event_bound": "2026-01-03"}
    assert api_tests._post(client, "/data/cuts", body, owner, "le").status_code == 422


def test_an_event_bound_after_as_of_is_allowed(data_world):
    _env, client, owner, api_tests = data_world
    body = {
        "connector_id": "local.files",
        "as_of": "2099-01-01T00:00:00Z",
        "event_bound": "2099-06-30T00:00:00Z",
    }
    _cut, executed = _execute(client, owner, api_tests, body, "3")
    assert executed["status"] == "succeeded", executed
    assert executed["result"]["row_date_coverage"]["rows"] == 2


def test_the_mcp_propose_cut_tool_lists_and_forwards_an_optional_event_bound(tmp_path, data_world):
    import asyncio

    import httpx

    from tessera_control.api import create_app
    from tessera_mcp.client import ControlClient
    from tessera_mcp.config import Config
    from tessera_mcp.data_tools import DATA_TOOL_SCOPES
    from tessera_mcp.server import create_server

    env, _client, _owner, api_tests = data_world
    api_tests._agent(env, ["data:read", "data:propose"], "mcp")
    reference = tmp_path / "agent.token"
    reference.write_text("synthetic-mcp-token-" + "x" * 30)
    reference.chmod(0o600)
    control = ControlClient(
        Config("http://127.0.0.1:8765", reference, env.project["id"], "planner.local"),
        httpx.ASGITransport(app=create_app(env.state)),
    )
    server = create_server(control, data_actions=frozenset(DATA_TOOL_SCOPES.values()))
    tool = {t.name: t for t in asyncio.run(server.list_tools())}["tessera_data_propose_cut"]
    schema = tool.inputSchema
    assert "event_bound" in schema["properties"]
    assert "event_bound" not in schema.get("required", [])
    result = asyncio.run(
        server.call_tool(
            "tessera_data_propose_cut",
            {
                "connector_id": "local.files",
                "as_of": "2099-01-01T00:00:00Z",
                "event_bound": "2026-01-03",
                "idempotency_key": "m1",
            },
        )
    )
    proposed = result[1] if isinstance(result, tuple) else result
    assert proposed["request"]["event_bound"] == "2026-01-03"


# -- event_floor (ADR 0342): an optional lower event bound, written only when set ------------


def test_cut_without_floor_is_byte_identical(tmp_path, data_world):
    """A cut and a cut request without ``event_floor`` (or ``fold_cut``) keep their bytes:
    the manifest, the rows, the stored request and its digest."""
    log = _closes(tmp_path)
    for name, extra in (("a", {}), ("b", {"event_floor": None})):
        write_cut(
            log,
            tmp_path / name,
            as_of="2027-06-01T00:00:00Z",
            sources=[SOURCE],
            event_bound="2026-12-31",
            **extra,
        )
    assert _read(tmp_path / "a") == _read(tmp_path / "b")
    assert "event_floor" not in json.loads(_read(tmp_path / "a")[0])
    # Through the API: the same body twice gives the same stored request and digest input.
    _env, client, owner, api_tests = data_world
    body = {
        "connector_id": "local.files",
        "as_of": "2099-01-01T00:00:00Z",
        "event_bound": "2026-01-03",
    }
    first = api_tests._post(client, "/data/cuts", body, owner, "nf1").json()
    second = api_tests._post(
        client, "/data/cuts", body | {"event_floor": None}, owner, "nf2"
    ).json()
    assert first["request"] == second["request"] == {**body, "kind": "as_of_cut"}
    from tessera_control.store import canonical_digest

    for row in (first, second):
        expected = canonical_digest({"id": row["id"], "kind": "cut", "request": first["request"]})
        assert row["request_digest"] == expected


def test_rows_before_the_event_floor_are_excluded(tmp_path):
    log = _closes(tmp_path)
    manifest = write_cut(
        log,
        tmp_path / "floored",
        as_of="2027-06-01T00:00:00Z",
        event_bound="2027-01-04",
        event_floor="2026-12-31",
    )
    raw, rows = _read(tmp_path / "floored")
    assert _event_times(rows) == ["2026-12-31T21:00:00Z", "2027-01-04T21:00:00Z"]
    assert manifest["event_floor"] == "2026-12-31"
    assert manifest["row_date_coverage"]["first"] == "2026-12-31T21:00:00Z"
    assert cut_available_at(raw, rows) == "2027-06-01T00:00:00Z"
    assert cut_event_floor(raw) == "2026-12-31"
    # An instant floor is inclusive at the instant.
    write_cut(
        log,
        tmp_path / "instant",
        as_of="2027-06-01T00:00:00Z",
        event_bound="2027-01-04",
        event_floor="2026-12-31T21:00:00Z",
    )
    assert _event_times(_read(tmp_path / "instant")[1])[0] == "2026-12-31T21:00:00Z"


def test_floor_needs_a_bound_and_must_not_pass_it(tmp_path):
    log = _closes(tmp_path)
    for index, (floor, bound) in enumerate(
        (("2026-12-31", None), ("2027-01-05", "2027-01-04"), ("2026-02-30", "2027-01-04"))
    ):
        with pytest.raises(DatedRowError):
            write_cut(
                log,
                tmp_path / f"bad{index}",
                as_of="2027-06-01T00:00:00Z",
                event_bound=bound,
                event_floor=floor,
            )
    assert check_event_floor("2027-01-04", "2027-01-04") == "2027-01-04"
    assert check_event_floor("2027-01-04T23:00:00Z", "2027-01-04") == "2027-01-04T23:00:00Z"


def test_cut_available_at_refuses_rows_before_the_floor(tmp_path):
    log = _closes(tmp_path)
    write_cut(
        log,
        tmp_path / "cut",
        as_of="2027-06-01T00:00:00Z",
        event_bound="2027-01-04",
        event_floor="2026-12-31",
    )
    raw, rows = _read(tmp_path / "cut")
    manifest = json.loads(raw)
    manifest["event_floor"] = "2027-01-01"  # a claim the rows do not satisfy
    forged = (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode()
    with pytest.raises(DatedRowError, match="before its event_floor"):
        cut_available_at(forged, rows)
    manifest["event_floor"] = "2027-02-01"  # after the bound
    with pytest.raises(DatedRowError):
        cut_event_coverage(json.dumps(manifest).encode())


def test_a_log_export_takes_no_event_floor(tmp_path, data_world):
    _env, client, owner, api_tests = data_world
    body = {"connector_id": "local.files", "kind": "log_export", "event_floor": "2026-01-03"}
    assert api_tests._post(client, "/data/cuts", body, owner, "lf").status_code == 422
    floor_only = {"connector_id": "local.files", "as_of": "2099-01-01T00:00:00Z"}
    response = api_tests._post(
        client, "/data/cuts", floor_only | {"event_floor": "2026-01-03"}, owner, "fo"
    )
    assert response.status_code == 422
    log_manifest = {"kind": "log", "event_floor": "2026-01-03"}
    with pytest.raises(DatedRowError):
        cut_event_coverage(json.dumps(log_manifest).encode())
    # The executed floored cut records the floor in its result.
    floored = floor_only | {"event_bound": "2026-01-05", "event_floor": "2026-01-03"}
    _cut, executed = _execute(client, owner, api_tests, floored, "fl")
    assert executed["status"] == "succeeded", executed
    assert executed["result"]["event_floor"] == "2026-01-03"
    assert executed["result"]["row_date_coverage"]["first"] == "2026-01-05T21:00:00Z"
    assert "field_last_dates" not in executed["result"]


def test_propose_cut_refuses_a_fold_cut_key(data_world):
    from tessera_control.store import StoreError

    env, _client, _owner, _api = data_world
    store = research_data_commands_store(env)
    owner = env.owner
    payload = {
        "connector_id": "local.files",
        "kind": "as_of_cut",
        "as_of": "2099-01-01T00:00:00Z",
        "fold_cut": {"plan_digest": "0" * 64, "role": "train"},
    }
    with pytest.raises(StoreError, match="fold_cut"):
        store.propose_cut(owner, "fk", payload)


def research_data_commands_store(env):
    from tessera_control.research_data_commands import ResearchDataStore

    return ResearchDataStore(env.state)
