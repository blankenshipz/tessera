"""Sealed window by date (ADR 0345): a locked plan's ``sealed_holdout.connectors`` keeps the
rows dated in its window inside the data API.

Core tests: the synthetic module (``tests/synthetic_research_module``) carries the
``plan_sealed_windows`` hook; only the digest test reads the Trading plan model, and it skips
when the optional package is absent. Synthetic placeholder connectors, dates and values only.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from synthetic_module_fixture import install_synthetic, synthetic_plan_content
from test_research_data_api import (  # noqa: F401 (_connectors is an autouse fixture)
    _agent,
    _connectors,
    _decide,
    _ingest,
    _post,
    _world,
)

from tessera_control import research_modules, smoke_credentials
from tessera_control.fold_input_tail import tail_refusal
from tessera_control.plan_seals import SealedWindow, plan_sealed_windows
from tessera_control.sealed_windows import clears
from tessera_control.store import _connect, canonical_digest, utc_now

# The local.files fixture holds one row, dated 2026-01-02T21:00:00Z.
WINDOW = ("2026-01-02", "2026-01-31")
SEALED_CONNECTOR = "local.files"
LATE_AS_OF = "2099-01-01T00:00:00Z"


@pytest.fixture(autouse=True)
def _synthetic(monkeypatch):
    install_synthetic(monkeypatch)
    yield
    research_modules._DISCOVERY.clear()


# -- helpers ---------------------------------------------------------------------------------


def _holdout(connectors=None, window=WINDOW) -> dict:
    holdout = {"start": window[0], "end": window[1]}
    if connectors is not None:
        holdout["connectors"] = list(connectors)
    return holdout


def lock(env, connectors=(SEALED_CONNECTOR,), *, experiment_id=None, window=WINDOW) -> str:
    """Write a LOCKED synthetic plan version straight into the control database (the next
    version of ``experiment_id``, or version 1 of a new experiment). Returns the experiment."""
    extension = synthetic_plan_content(
        sealed_holdout=_holdout(None if connectors is None else connectors, window)
    )
    content = {"title": "Synthetic plan", "extensions": {"synthetic": extension}}
    digest = canonical_digest(content)
    now = utc_now()
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        if experiment_id is None:
            experiment_id = "rexp_" + uuid.uuid4().hex
            connection.execute(
                "INSERT INTO experiment_definitions (id, kind, title, org_id, created_at,"
                " created_by) VALUES (?, 'plan', 'Synthetic plan', 'org_local', ?, 'test')",
                (experiment_id, now),
            )
        version = connection.execute(
            "SELECT COALESCE(MAX(version), 0) + 1 FROM experiment_definition_versions"
            " WHERE experiment_id=?",
            (experiment_id,),
        ).fetchone()[0]
        connection.execute(
            """INSERT INTO experiment_definition_versions
            (id, experiment_id, version, status, content_json, content_digest, proposal_digest,
             created_at, created_by, created_org_id, decided_at, decided_by)
            VALUES (?, ?, ?, 'locked', ?, ?, ?, ?, 'test', 'org_local', ?, 'test')""",
            (
                "rexver_" + uuid.uuid4().hex,
                experiment_id,
                version,
                json.dumps(content, sort_keys=True),
                digest,
                digest,
                now,
                now,
            ),
        )
        connection.commit()
    finally:
        connection.close()
    return experiment_id


def windows(env) -> list[SealedWindow]:
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        return plan_sealed_windows(connection)
    finally:
        connection.close()


@pytest.fixture
def world(tmp_path):
    env, client, owner = _world(tmp_path)
    proposer = _agent(env, ["data:read", "data:propose"], "proposer")
    reader = _agent(env, ["data:read"], "reader")
    row = _ingest(client, owner, "ingest").json()
    ran = _decide(client, f"/data/ingests/{row['id']}/run", row, owner, "ingest-run").json()
    assert ran["status"] == "succeeded", ran
    return env, client, owner, proposer, reader


def propose(client, headers, key=None, **body):
    payload = {"connector_id": SEALED_CONNECTOR, "as_of": LATE_AS_OF} | body
    payload = {k: v for k, v in payload.items() if v is not None}
    return _post(client, "/data/cuts", payload, headers, key or uuid.uuid4().hex)


def execute(client, owner, row):
    return _decide(client, f"/data/cuts/{row['id']}/execute", row, owner, uuid.uuid4().hex)


def proposed_and_executed(client, owner, **body) -> dict:
    row = propose(client, owner, **body)
    assert row.status_code == 201, row.text
    done = execute(client, owner, row.json())
    assert done.status_code == 200 and done.json()["status"] == "succeeded", done.text
    return done.json()


def refused(response, code="sealed_window_refused") -> str:
    assert response.status_code == 409, response.text
    assert response.json()["code"] == code, response.text
    return response.json()["detail"]


def status_of(client, owner, request_id) -> str:
    return client.get(f"/data/requests/{request_id}", headers=owner).json()["status"]


# -- acceptance (ADR 0345) -------------------------------------------------------------------


def test_plan_without_connectors_keeps_digest_and_seals_nothing(world):
    env, client, owner, proposer, _reader = world
    tessera_trading = pytest.importorskip("tessera_trading")
    example = tessera_trading.example_experiment()
    model = tessera_trading.TradingExperiment
    plain = model.model_validate(example).model_dump(mode="json")
    explicit_none = dict(example)
    explicit_none["sealed_holdout"] = {**example["sealed_holdout"], "connectors": None}
    assert "connectors" not in plain["sealed_holdout"]
    assert plain == example
    assert canonical_digest(model.model_validate(explicit_none).model_dump(mode="json")) == (
        canonical_digest(example)
    )
    assert tessera_trading.plan_sealed_windows(example) == []
    assert len(model.__pydantic_decorators__.model_serializers) == 1

    # Core: a locked plan without ``connectors`` declares no window; every route as today.
    lock(env, connectors=None)
    assert windows(env) == []
    assert client.get("/data/sealed-windows", headers=owner).json()["windows"] == []
    done = proposed_and_executed(client, owner)
    assert client.get(f"/data/cuts/{done['id']}/export", headers=proposer).status_code == 200
    assert propose(client, proposer, kind="log_export", as_of=None).status_code == 201


def test_unbounded_cut_refused_at_propose_and_execute(world):
    env, client, owner, proposer, _reader = world
    before = propose(client, proposer)
    assert before.status_code == 201
    lock(env)
    detail = refused(propose(client, proposer))
    assert SEALED_CONNECTOR in detail and WINDOW[0] in detail and WINDOW[1] in detail
    assert "rexp_" not in detail and "synthetic" not in detail and "project" not in detail
    refused(execute(client, owner, before.json()))
    assert status_of(client, owner, before.json()["id"]) == "proposed"


def test_log_export_refused(world):
    env, client, owner, proposer, _reader = world
    pending = propose(client, proposer, kind="log_export", as_of=None).json()
    lock(env)
    refused(propose(client, proposer, kind="log_export", as_of=None))
    refused(propose(client, owner, kind="log_export", as_of=None))
    refused(execute(client, owner, pending))
    assert status_of(client, owner, pending["id"]) == "proposed"


@pytest.mark.parametrize("as_of", ["2026-01-01T00:00:00Z", "2026-01-15T00:00:00Z", LATE_AS_OF])
def test_bound_before_window_is_allowed_whatever_as_of(world, as_of):
    env, client, owner, proposer, reader = world
    lock(env)
    row = propose(client, proposer, as_of=as_of, event_bound="2026-01-01")
    assert row.status_code == 201, row.text
    done = execute(client, owner, row.json()).json()
    assert done["status"] == "succeeded", done
    exported = client.get(f"/data/cuts/{done['id']}/export", headers=reader)
    assert exported.status_code == 200, exported.text
    assert client.get(f"/data/cuts/{done['id']}/availability", headers=reader).status_code == 200


def test_bound_on_first_sealed_day_is_refused(world):
    env, client, _owner, proposer, _reader = world
    lock(env)
    refused(propose(client, proposer, event_bound=WINDOW[0]))
    refused(propose(client, proposer, event_bound="2026-01-15"))
    refused(propose(client, proposer, event_bound="2026-03-01"))  # after, with no floor


@pytest.mark.parametrize(
    ("bound", "allowed"),
    [
        ("2026-01-01T23:59:59Z", True),
        ("2026-01-02T00:00:00Z", False),
        ("2026-01-01", True),
        ("2026-01-02", False),
        ("2026-01-02T00:00:01Z", False),
    ],
)
def test_instant_bound_compares_like_tail_refusal(world, bound, allowed):
    env, client, _owner, proposer, _reader = world
    window = SealedWindow("m", "e", "sealed_holdout", SEALED_CONNECTOR, *WINDOW)
    far = datetime(2099, 1, 1, tzinfo=UTC)
    tail = tail_refusal(
        available_at=far,
        test_end=far,
        tail_days=1,
        event_bound=bound,
        limit=far,
        sealed_start=WINDOW[0],
    )
    assert (tail is None) is allowed
    assert clears(window, event_bound=bound, event_floor=None) is allowed
    lock(env)
    response = propose(client, proposer, event_bound=bound)
    if allowed:
        assert response.status_code == 201, response.text
    else:
        refused(response)


def test_last_fold_tail_cut_is_allowed_and_still_admitted(world):
    # The last fold's test inputs: knowable after the sealed start (inside the plan's tail),
    # but bounded before it. The date seal allows the cut; admission's tail rule is unchanged.
    env, client, owner, proposer, reader = world
    lock(env)
    as_of = "2026-01-20T00:00:00Z"
    row = propose(client, proposer, as_of=as_of, event_bound="2026-01-01")
    assert row.status_code == 201, row.text
    done = execute(client, owner, row.json()).json()
    assert done["status"] == "succeeded", done
    assert client.get(f"/data/cuts/{done['id']}/export", headers=reader).status_code == 200
    test_end = datetime(2025, 12, 31, 23, 59, 59, tzinfo=UTC)
    assert (
        tail_refusal(
            available_at=datetime(2026, 1, 20, tzinfo=UTC),
            test_end=test_end,
            tail_days=30,
            event_bound="2026-01-01",
            limit=test_end + timedelta(days=2),
            sealed_start=WINDOW[0],
        )
        is None
    )


def test_cut_proposed_before_lock_is_refused_at_execute_after_lock(world):
    env, client, owner, proposer, _reader = world
    bounded = propose(client, proposer, event_bound="2026-01-15").json()
    unbounded = propose(client, proposer).json()
    lock(env)
    for row in (bounded, unbounded):
        refused(execute(client, owner, row))
        assert status_of(client, owner, row["id"]) == "proposed"


def test_pre_lock_cut_export_refused_after_lock(world):
    env, client, owner, _proposer, reader = world
    done = proposed_and_executed(client, owner)
    bounded = proposed_and_executed(client, owner, event_bound="2026-01-02")
    for row in (done, bounded):
        assert client.get(f"/data/cuts/{row['id']}/export", headers=reader).status_code == 200
    lock(env)
    for row in (done, bounded):
        for path in ("export", "availability"):
            refused(client.get(f"/data/cuts/{row['id']}/{path}", headers=reader))
            refused(client.get(f"/data/cuts/{row['id']}/{path}", headers=owner))
    # get_request, list_requests, journal and verify_log return no rows and are unchanged.
    assert client.get(f"/data/requests/{done['id']}", headers=reader).status_code == 200
    assert client.get("/data/requests", headers=reader).status_code == 200
    assert client.get(f"/data/journal/{SEALED_CONNECTOR}", headers=reader).status_code == 200
    assert client.get(f"/data/logs/{SEALED_CONNECTOR}/verify", headers=reader).status_code == 200


def test_superseded_locked_version_still_seals(world):
    env, client, _owner, proposer, _reader = world
    experiment_id = lock(env)
    lock(env, connectors=None, experiment_id=experiment_id)  # re-lock without the field
    assert [(w.connector_id, w.start, w.end) for w in windows(env)] == [(SEALED_CONNECTOR, *WINDOW)]
    refused(propose(client, proposer))


def test_other_connector_is_unaffected(world):
    env, client, owner, proposer, reader = world
    lock(env, connectors=("vendor.other",))
    done = proposed_and_executed(client, owner)
    assert client.get(f"/data/cuts/{done['id']}/export", headers=reader).status_code == 200
    assert propose(client, proposer, kind="log_export", as_of=None).status_code == 201


@pytest.mark.parametrize("broken", ["windows", "inputs"])
def test_unreadable_hook_refuses_all_cuts(world, monkeypatch, broken):
    env, client, owner, proposer, reader = world
    done = proposed_and_executed(client, owner)
    pending = propose(client, proposer).json()
    lock(env, connectors=("vendor.other",))
    module = __import__("synthetic_research_module")

    def boom(extension):
        raise RuntimeError("broken hook")

    # The windows hook itself, or the byte-seal tripwire, fails: every connector refuses.
    hook = "plan_sealed_windows" if broken == "windows" else "plan_sealed_inputs"
    monkeypatch.setattr(module, hook, boom)
    refused(propose(client, proposer), "plan_seal_unreadable")
    refused(propose(client, owner, event_bound="2020-01-01"), "plan_seal_unreadable")
    refused(execute(client, owner, pending), "plan_seal_unreadable")
    assert status_of(client, owner, pending["id"]) == "proposed"
    for path in ("export", "availability"):
        refused(
            client.get(f"/data/cuts/{done['id']}/{path}", headers=reader), "plan_seal_unreadable"
        )
    listed = client.get("/data/sealed-windows", headers=reader).json()
    assert listed["state"] == "unreadable" and listed["windows"] == []
    assert listed["refusal"] == {
        "code": "plan_seal_unreadable",
        "detail": "the plan seals could not be read",
    }
    owner_view = client.get("/data/sealed-windows", headers=owner).json()
    assert owner_view["state"] == "unreadable" and "rexp_" not in json.dumps(owner_view)


@pytest.mark.parametrize(
    "value",
    [
        None,
        {"name": "x"},
        [{"name": "s", "connector_id": "local.files", "start": "2026-01-02"}],
        [{"name": "s", "connector_id": "", "start": "2026-01-02", "end": "2026-01-03"}],
        [{"name": "", "connector_id": "local.files", "start": "2026-01-02", "end": "2026-01-03"}],
        [{"name": "s", "connector_id": "local.files", "start": "2026-02-30", "end": "2026-03-01"}],
        [{"name": "s", "connector_id": "local.files", "start": "2026-01-03", "end": "2026-01-02"}],
        [{"name": "s", "connector_id": "local.files", "start": 20260102, "end": "2026-01-03"}],
        [
            {
                "name": "s",
                "connector_id": "local.files",
                "start": "2026-01-02",
                "end": "2026-01-03",
                "extra": 1,
            }
        ],
    ],
)
def test_malformed_window_refuses_every_connector(world, monkeypatch, value):
    env, client, _owner, proposer, _reader = world
    lock(env, connectors=("vendor.other",))
    module = __import__("synthetic_research_module")
    monkeypatch.setattr(module, "plan_sealed_windows", lambda extension: value)
    refused(propose(client, proposer, event_bound="2020-01-01"), "plan_seal_unreadable")


def test_agent_403_precedes_409(world):
    env, client, owner, proposer, reader = world
    pending = propose(client, proposer).json()
    done = proposed_and_executed(client, owner)
    lock(env)
    denied = propose(client, reader)
    assert (denied.status_code, denied.json()["code"]) == (403, "forbidden")
    agent_execute = execute(client, proposer, pending)
    assert agent_execute.status_code == 403
    assert agent_execute.json()["code"] == "owner_route_denied"
    nobody = _agent(env, ["experiments:read"], "nobody")
    for path in ("export", "availability"):
        assert client.get(f"/data/cuts/{done['id']}/{path}", headers=nobody).status_code == 403
    assert client.get("/data/sealed-windows", headers=nobody).status_code == 403
    missing = execute(client, owner, {"id": "dreq_" + "0" * 32, "request_digest": "0" * 64})
    assert missing.status_code == 404
    assert client.get("/data/cuts/dreq_" + "0" * 32 + "/export", headers=reader).status_code == (
        404
    )
    refused(propose(client, proposer))


def test_owner_is_refused_too(world):
    env, client, owner, _proposer, _reader = world
    pending = propose(client, owner).json()
    done = proposed_and_executed(client, owner)
    lock(env)
    refused(propose(client, owner))
    refused(propose(client, owner, kind="log_export", as_of=None))
    refused(execute(client, owner, pending))
    refused(client.get(f"/data/cuts/{done['id']}/export", headers=owner))


# -- event_floor, the read route and the builder ---------------------------------------------


@pytest.mark.parametrize(
    ("floor", "allowed"),
    [
        ("2026-02-01", True),
        ("2026-01-31", False),
        ("2026-02-01T00:00:00Z", True),
        ("2026-01-31T23:59:59Z", False),
    ],
)
def test_event_floor_after_the_window_clears_it(world, floor, allowed):
    env, client, owner, proposer, reader = world
    lock(env)
    response = propose(client, proposer, event_bound="2026-03-01", event_floor=floor)
    if not allowed:
        refused(response)
        return
    assert response.status_code == 201, response.text
    done = execute(client, owner, response.json()).json()
    assert done["status"] == "succeeded" and done["result"]["event_floor"] == floor, done
    exported = client.get(f"/data/cuts/{done['id']}/export", headers=reader)
    assert exported.status_code == 200, exported.text


def test_floor_cut_executed_before_lock_exports_only_when_it_clears(world):
    env, client, owner, _proposer, reader = world
    clear = proposed_and_executed(client, owner, event_bound="2026-03-01", event_floor="2026-02-01")
    inside = proposed_and_executed(
        client, owner, event_bound="2026-03-01", event_floor="2026-01-31"
    )
    lock(env)
    assert client.get(f"/data/cuts/{clear['id']}/export", headers=reader).status_code == 200
    refused(client.get(f"/data/cuts/{inside['id']}/export", headers=reader))


def test_sealed_windows_read_owner_sees_plan_agent_does_not(world):
    env, client, owner, _proposer, reader = world
    empty = client.get("/data/sealed-windows", headers=reader)
    assert empty.status_code == 200
    assert empty.json()["windows"] == [] and empty.json()["state"] == "ok"
    experiment_id = lock(env, connectors=(SEALED_CONNECTOR, "vendor.other"))
    lock(env, experiment_id=experiment_id)  # the same window again, deduplicated
    agent = client.get("/data/sealed-windows", headers=reader).json()
    assert agent["windows"] == [
        {"connector_id": SEALED_CONNECTOR, "start": WINDOW[0], "end": WINDOW[1], "installed": True},
        {"connector_id": "vendor.other", "start": WINDOW[0], "end": WINDOW[1], "installed": False},
    ]
    assert "rexp_" not in json.dumps(agent) and "synthetic" not in json.dumps(agent)
    mine = client.get("/data/sealed-windows", headers=owner).json()
    assert mine["windows"][0] == {
        "connector_id": SEALED_CONNECTOR,
        "start": WINDOW[0],
        "end": WINDOW[1],
        "installed": True,
        "module_id": "tessera.synthetic",
        "experiment_id": experiment_id,
    }
    pinned = client.get(f"/data/sealed-windows?as_of_cursor={agent['cursor']}", headers=reader)
    assert pinned.status_code == 200 and pinned.json() == agent
    grant = smoke_credentials.issue(env.state, env.project["id"], "smoke.local")
    approver = {"Authorization": f"Bearer {grant['approver_token']}"}
    seen = client.get("/data/sealed-windows", headers=approver)
    assert seen.status_code == 200 and seen.json()["windows"] == agent["windows"]


def test_builder_routes_refuse_sealed_after_relock_with_connectors(tmp_path, monkeypatch):
    from test_fold_cut_builder import SEALED, WINTER, body, dry_run, make_lock, make_world

    world = make_world(tmp_path, monkeypatch)
    fold = make_lock(world, WINTER)
    # Version 1: no connectors; the sealed cut is buildable (ADR 0342's two-lock sequence).
    experiment_id = lock(world.env, connectors=None, window=SEALED)
    assert dry_run(world, body([fold])).status_code == 200
    # Version 2 names the connector: the sealed role is refused whole; the rest stays.
    lock(world.env, experiment_id=experiment_id, window=SEALED)
    for roles in (["train", "test", "sealed"], ["sealed"]):
        refused(dry_run(world, body([fold], roles=roles)))
        response = _post(
            world.client, "/data/fold-cuts", body([fold], roles=roles), world.owner, "fc" + roles[0]
        )
        refused(response)
    assert dry_run(world, body([fold], roles=["train", "test"])).status_code == 200
    created = _post(
        world.client, "/data/fold-cuts", body([fold], roles=["train", "test"]), world.proposer, "k"
    )
    assert created.status_code == 201, created.text


def test_owner_cli_and_mcp_read_the_sealed_windows(world, tmp_path, capsys):
    import asyncio

    import httpx
    from test_research_data_api import _cli

    from tessera_control.api import create_app
    from tessera_control.research_owner_cli import _READS
    from tessera_mcp.client import ControlClient
    from tessera_mcp.config import Config

    env, client, _owner, _proposer, _reader = world
    experiment_id = lock(env)
    header = ["--owner-header", str(env.state / "owner.header")]
    code, shown = _cli(client, ["data", "sealed-windows", *header], capsys)
    assert code == 0 and shown["state"] == "ok", shown
    assert shown["windows"][0]["experiment_id"] == experiment_id
    assert ("data", "sealed-windows") in _READS
    reference = tmp_path / "agent.token"
    reference.write_text("synthetic-reader-token-" + "x" * 30)
    reference.chmod(0o600)
    control = ControlClient(
        Config("http://127.0.0.1:8765", reference, env.project["id"], "planner.local"),
        httpx.ASGITransport(app=create_app(env.state)),
    )
    listed = asyncio.run(control.data_sealed_windows())
    assert listed["windows"] == [
        {"connector_id": SEALED_CONNECTOR, "start": WINDOW[0], "end": WINDOW[1], "installed": True}
    ]
    pinned = asyncio.run(control.data_sealed_windows(as_of_cursor=listed["cursor"]))
    assert pinned == listed


# -- review fixes (Fable review 1221) ------------------------------------------------------


def test_window_on_an_unknown_connector_is_flagged_not_installed(world):
    """P2-2: a typo seals nothing; the read says so, and the lock is not refused."""
    env, client, owner, _proposer, reader = world
    lock(env, connectors=("vendor.eqiuty",))
    for headers in (reader, owner):
        listed = client.get("/data/sealed-windows", headers=headers).json()
        assert [(w["connector_id"], w["installed"]) for w in listed["windows"]] == [
            ("vendor.eqiuty", False)
        ]
    from tessera_control.api import create_app

    schema = create_app(env.state).openapi()["components"]["schemas"]["SealedWindowOut"]
    assert {"installed", "module_id", "experiment_id"} <= set(schema["properties"])
    assert "installed" in schema["required"] and "module_id" not in schema["required"]


def _strip_event_claim(directory) -> None:
    manifest_path = directory / "dated-rows.json"
    manifest = json.loads(manifest_path.read_bytes())
    for key in ("event_bound", "event_floor", "row_date_coverage"):
        manifest.pop(key, None)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")


def _cut_directory(env, request_id):
    from tessera_control.research_data_commands import ResearchDataStore

    return ResearchDataStore(env.state).storage().cut_directory(request_id)


def test_export_check_reads_the_on_disk_manifest_not_the_stored_request(world):
    """P2-3: the stored request's bound clears the window; a manifest on disk without the
    bound is unbounded and refused; a malformed manifest is refused too."""
    env, client, owner, _proposer, reader = world
    stripped = proposed_and_executed(client, owner, event_bound="2026-01-01")
    broken = proposed_and_executed(client, owner, event_bound="2026-01-01")
    lock(env)
    for row in (stripped, broken):
        assert client.get(f"/data/cuts/{row['id']}/export", headers=reader).status_code == 200
    _strip_event_claim(_cut_directory(env, stripped["id"]))
    assert (
        client.get(f"/data/requests/{stripped['id']}", headers=reader).json()["request"][
            "event_bound"
        ]
        == "2026-01-01"
    )
    refused(client.get(f"/data/cuts/{stripped['id']}/export", headers=reader))
    (_cut_directory(env, broken["id"]) / "dated-rows.json").write_text("{not json")
    refused(client.get(f"/data/cuts/{broken['id']}/export", headers=reader), "dated_rows_invalid")


@pytest.mark.parametrize(
    "manifest",
    [
        b"{not json",
        b"[]",
        json.dumps({"kind": "as_of_cut", "event_bound": "2026-13-45"}).encode(),
        json.dumps(
            {
                "kind": "as_of_cut",
                "event_bound": "2026-01-01",
                "row_date_coverage": {"first": None, "last": None, "rows": 0},
                "event_floor": 20260101,
            }
        ).encode(),
    ],
)
def test_export_window_check_fails_closed_on_an_unverifiable_manifest(manifest):
    """P2-3: the ``except`` branch of ``_check_export_window``: a claim that cannot be read
    counts as unbounded, so a sealed connector refuses it; an unsealed one passes."""
    from tessera_control.research_data_commands import ResearchDataStore
    from tessera_control.store import Conflict

    window = SealedWindow("m", "e", "sealed_holdout", SEALED_CONNECTOR, *WINDOW)
    with pytest.raises(Conflict, match="sealed_window_refused"):
        ResearchDataStore._check_export_window([window], SEALED_CONNECTOR, manifest)
    ResearchDataStore._check_export_window([window], "vendor.other", manifest)


def test_log_export_executed_before_the_lock_cannot_be_exported_after_it(world):
    """P2-3: only ``as_of_cut`` was covered; a log export made before the lock is refused."""
    env, client, owner, _proposer, reader = world
    row = propose(client, owner, kind="log_export", as_of=None)
    assert row.status_code == 201, row.text
    done = execute(client, owner, row.json()).json()
    assert done["status"] == "succeeded", done
    assert client.get(f"/data/cuts/{done['id']}/export", headers=reader).status_code == 200
    lock(env)
    for path in ("export", "availability"):
        detail = refused(client.get(f"/data/cuts/{done['id']}/{path}", headers=reader))
        assert "a log export" in detail and "this cut" not in detail


LATER_WINDOW = ("2026-03-01", "2026-03-31")


@pytest.mark.parametrize(
    ("bound", "floor", "allowed"),
    [
        ("2026-01-01", None, True),  # before both windows
        ("2026-02-28", "2026-02-01", True),  # past the earlier, before the later
        ("2026-03-15", "2026-02-01", False),  # inside the later
        ("2026-05-01", "2026-04-01", True),  # floor past both
        ("2026-05-01", "2026-03-31", False),  # floor on the later window's last day
    ],
)
def test_two_windows_on_one_connector(world, bound, floor, allowed):
    """P2-3: every window sealing the connector must be cleared."""
    env, client, owner, proposer, reader = world
    lock(env)
    lock(env, window=LATER_WINDOW)
    sealed = [w for w in windows(env) if w.connector_id == SEALED_CONNECTOR]
    assert sorted((w.start, w.end) for w in sealed) == [WINDOW, LATER_WINDOW]
    response = propose(client, proposer, event_bound=bound, event_floor=floor)
    if not allowed:
        detail = refused(response)
        assert LATER_WINDOW[0] in detail and LATER_WINDOW[1] in detail
        return
    assert response.status_code == 201, response.text
    done = execute(client, owner, response.json()).json()
    assert done["status"] == "succeeded", done
    assert client.get(f"/data/cuts/{done['id']}/export", headers=reader).status_code == 200


def test_window_refusal_fails_closed_on_a_non_string_floor():
    """P3-3: a non-string bound or floor refuses instead of raising ``TypeError``."""
    from tessera_control.sealed_windows import window_refusal

    window = SealedWindow("m", "e", "sealed_holdout", SEALED_CONNECTOR, *WINDOW)
    for bound, floor in ((None, 20260201), (20251231, None)):
        assert window_refusal(
            [window],
            connector_id=SEALED_CONNECTOR,
            kind="as_of_cut",
            event_bound=bound,
            event_floor=floor,
        )


# -- P1-1: a lock whose windows would be unreadable is refused ------------------------------


def _plan_content(sealed_holdout: dict) -> dict:
    from test_research_experiments import content

    return content(extensions={"synthetic": synthetic_plan_content(sealed_holdout=sealed_holdout)})


def _propose_plan(client, owner, sealed_holdout: dict) -> dict:
    created = _post(
        client, "/experiments", {"content": _plan_content(sealed_holdout)}, owner, uuid.uuid4().hex
    )
    assert created.status_code == 201, created.text
    return created.json()["version"]


def _lock_plan(client, owner, version):
    return _post(
        client,
        f"/experiments/versions/{version['id']}/lock",
        {"expected_content_digest": version["content_digest"]},
        owner,
        uuid.uuid4().hex,
    )


@pytest.mark.parametrize("broken", ["impossible_day", "hook_raises", "hook_shape"])
def test_a_lock_whose_windows_are_unreadable_is_refused_and_data_keeps_working(
    world, monkeypatch, broken
):
    env, client, owner, proposer, reader = world
    before = proposed_and_executed(client, owner)
    holdout = {"start": "2026-01-02", "end": "2026-01-31", "connectors": [SEALED_CONNECTOR]}
    if broken == "impossible_day":
        holdout["start"] = "2026-02-30"  # the synthetic Day, like Trading's, is a pattern only
        holdout["end"] = "2026-03-01"
    else:
        module = __import__("synthetic_research_module")
        if broken == "hook_raises":

            def boom(extension):
                raise RuntimeError("broken hook")

            monkeypatch.setattr(module, "plan_sealed_windows", boom)
        else:
            monkeypatch.setattr(module, "plan_sealed_windows", lambda extension: [{"x": 1}])
    version = _propose_plan(client, owner, holdout)
    preview = client.get(f"/experiments/versions/{version['id']}/lock-preview", headers=owner)
    assert preview.status_code == 200, preview.text
    assert "experiment_content_invalid" in preview.json()["blockers"]
    response = _lock_plan(client, owner, version)
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "experiment_content_invalid", response.text
    assert "sealed windows" in response.json()["detail"]
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        status = connection.execute(
            "SELECT status FROM experiment_definition_versions WHERE id=?", (version["id"],)
        ).fetchone()[0]
    finally:
        connection.close()
    assert status == "proposed"
    # Nothing locked: the windows stay readable and every data route still answers.
    assert windows(env) == []
    listed = client.get("/data/sealed-windows", headers=reader).json()
    assert listed["state"] == "ok" and listed["windows"] == []
    assert propose(client, proposer).status_code == 201
    assert client.get(f"/data/cuts/{before['id']}/export", headers=reader).status_code == 200


def test_a_lock_with_readable_windows_seals_through_the_lock_route(world):
    env, client, owner, proposer, _reader = world
    holdout = {"start": "2026-01-02", "end": "2026-01-31", "connectors": [SEALED_CONNECTOR]}
    version = _propose_plan(client, owner, holdout)
    locked = _lock_plan(client, owner, version)
    assert locked.status_code == 200, locked.text
    assert [(w.connector_id, w.start, w.end) for w in windows(env)] == [(SEALED_CONNECTOR, *WINDOW)]
    refused(propose(client, proposer))
