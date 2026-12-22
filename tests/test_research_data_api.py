"""Data API (ADR 0199): agents propose ingests and cuts; only the owner runs them."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from typing import Any, ClassVar

import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict

from tessera_control import research_data_commands
from tessera_control.api import create_app
from tessera_control.approval_trust import DESKTOP_OWNER_LABEL
from tessera_control.connector_kit import (
    Connector,
    ConnectorError,
    ConnectorLimits,
    FetchContext,
    Observation,
    RawPayload,
)
from tessera_control.research_data_config import write_private

SECRET = "sk-test-0123456789abcdef"


class KeyedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    series: str


class KeyedConnector(Connector):
    """A synthetic keyed vendor: one row per run; fails loudly with its key in the text."""

    connector_id = "test.keyed"
    connector_version = "1"
    licence_label = "synthetic"
    request_model = KeyedRequest
    secret_names: ClassVar[tuple[str, ...]] = ("api_key",)
    limits = ConnectorLimits(max_runs_per_day=3, max_window_days=31, cost_cents_per_run=0)

    def __init__(self, key: str):
        self.key = key

    @classmethod
    def from_operator(cls, settings: Mapping[str, Any], secrets: Mapping[str, str]):
        return cls(secrets["api_key"])

    def fetch(self, request, context: FetchContext) -> Iterable[RawPayload]:
        if request["series"] == "boom":
            raise ConnectorError(f"vendor said no to https://vendor.example/x?api_key={self.key}")
        yield RawPayload(
            reference=f"vendor:{request['series']}:{request['window']['start']}",
            content=b"7",
            retrieved_at=context.now(),
        )

    def normalize(self, payload: RawPayload) -> Iterable[Observation]:
        yield Observation(entity="e1", field="x", event_time="2026-01-02T00:00:00Z", value=7)


@pytest.fixture(autouse=True)
def _connectors(monkeypatch):
    monkeypatch.setitem(research_data_commands.BUILTIN_CONNECTORS, "test.keyed", KeyedConnector)
    monkeypatch.setattr(research_data_commands, "discover_connectors", lambda: ())


def _world(tmp_path, *, configure=True, **connector):
    env = Env(tmp_path)
    if configure:
        files = tmp_path / "files"
        files.mkdir()
        (files / "day.csv").write_text(
            "entity,field,event_time,value\ns1,close,2026-01-02T21:00:00Z,10.5\n"
        )
        config = {
            "data_root": str(tmp_path / "data"),
            "connectors": {
                "local.files": {"settings": {"root": str(files)}, **connector},
                "test.keyed": {"secrets": {"api_key": "credential-ref:keyed-key"}},
            },
        }
        write_private(env.state / "research-data.json", json.dumps(config))
        secrets = env.state / "research-data-secrets"
        secrets.mkdir(mode=0o700)
        write_private(secrets / "keyed-key", SECRET + "\n")
    client = TestClient(create_app(env.state), raise_server_exceptions=False)
    name, value = (env.state / "owner.header").read_text().strip().split(": ", 1)
    owner = {name: value, "X-Tessera-Automation": DESKTOP_OWNER_LABEL}
    return env, client, owner


def _agent(env, scopes, name):
    env.agent(scopes, name=name)
    return {
        "Authorization": f"Bearer synthetic-{name}-token-" + "x" * 30,
        "X-Agent-Destination": "planner.local",
    }


def _post(client, path, body, headers, key):
    return client.post(path, headers=headers | {"Idempotency-Key": key}, json=body)


def _ingest(client, headers, key="p1", **body):
    payload = {
        "connector_id": "local.files",
        "request": {"paths": ["day.csv"]},
        "window": {"start": "2026-01-02", "end": "2026-01-02"},
    } | body
    return _post(client, "/data/ingests", payload, headers, key)


def _decide(client, path, row, headers, key):
    return _post(client, path, {"expected_request_digest": row["request_digest"]}, headers, key)


def test_agents_list_connectors_and_propose_but_only_the_owner_runs(tmp_path):
    env, client, owner = _world(tmp_path)
    reader = _agent(env, ["data:read"], "reader")
    proposer = _agent(env, ["data:read", "data:propose"], "proposer")
    listed = client.get("/data/connectors", headers=reader).json()
    local = next(c for c in listed["connectors"] if c["connector_id"] == "local.files")
    assert local["runnable"] and local["configured"] and local["known_at_basis"] == "retrieved"
    assert local["request_schema"]["properties"]["paths"]
    keyed = next(c for c in listed["connectors"] if c["connector_id"] == "test.keyed")
    assert keyed["secret_names"] == ["api_key"] and SECRET not in json.dumps(listed)
    assert _ingest(client, reader).status_code == 403
    proposed = _ingest(client, proposer)
    assert proposed.status_code == 201, proposed.text
    row = proposed.json()
    assert row["status"] == "proposed" and row["request"]["window"]["start"] == "2026-01-02"
    path = f"/data/ingests/{row['id']}/run"
    assert _decide(client, path, row, proposer, "r0").status_code == 403
    stale = _post(client, path, {"expected_request_digest": "0" * 64}, owner, "r1")
    assert stale.status_code == 409 and stale.json()["detail"].startswith(
        "data_request_digest_stale"
    )
    ran = _decide(client, path, row, owner, "r2")
    assert ran.status_code == 200, ran.text
    assert ran.json()["status"] == "succeeded" and ran.json()["result"]["appended"] == 1
    again = _decide(client, path, row, owner, "r3")
    assert again.json()["detail"].startswith("data_request_not_pending")
    journal = client.get("/data/journal/local.files", headers=reader).json()
    assert [e["status"] for e in journal["ingests"]] == ["appended"]
    assert journal["interrupted"] == []
    verified = client.get("/data/logs/local.files/verify", headers=reader).json()
    assert verified["ok"] and verified["entries"] == 1


def test_requests_are_validated_and_secret_fields_refused(tmp_path):
    env, client, _owner = _world(tmp_path)
    proposer = _agent(env, ["data:read", "data:propose"], "proposer")
    bad = _ingest(client, proposer, "p1", request={"paths": ["../etc/passwd"]})
    assert bad.json()["detail"].startswith("ingest_request_invalid")
    keyed = _ingest(
        client, proposer, "p2", connector_id="test.keyed", request={"series": "a", "api_key": "x"}
    )
    assert keyed.json()["detail"].startswith("ingest_request_invalid")
    long = _ingest(
        client,
        proposer,
        "p3",
        connector_id="test.keyed",
        request={"series": "a"},
        window={"start": "2026-01-01", "end": "2026-03-01"},
    )
    assert long.json()["detail"].startswith("ingest_window_too_long")
    unknown = _ingest(client, proposer, "p4", connector_id="vendor.nope")
    assert unknown.json()["detail"].startswith("connector_unknown")


def test_runs_are_rate_limited_per_connector_and_day(tmp_path):
    env, client, owner = _world(tmp_path, max_runs_per_day=1)
    first = _ingest(client, owner, "p1").json()
    second = _ingest(client, owner, "p2").json()
    assert (
        _decide(client, f"/data/ingests/{first['id']}/run", first, owner, "r1").status_code == 200
    )
    limited = _decide(client, f"/data/ingests/{second['id']}/run", second, owner, "r2")
    assert limited.status_code == 409 and limited.json()["detail"].startswith("ingest_rate_limited")
    listed = client.get("/data/connectors", headers=owner).json()
    local = next(c for c in listed["connectors"] if c["connector_id"] == "local.files")
    assert (
        local["limits"]["max_runs_per_day"] == 1
        and local["declared_limits"]["max_runs_per_day"] == 4
    )


class CountingConnector(KeyedConnector):
    """Counts vendor responses, like the HTTP adapters: ``down`` never gets one."""

    connector_id = "test.counting"
    limits = ConnectorLimits(max_runs_per_day=1, max_window_days=31, cost_cents_per_run=0)

    def __init__(self, key: str):
        super().__init__(key)
        self.vendor_responses = 0

    @classmethod
    def from_operator(cls, settings: Mapping[str, Any], secrets: Mapping[str, str]):
        if settings.get("broken"):
            raise ConnectorError("bad operator settings")
        return super().from_operator(settings, secrets)

    def fetch(self, request, context: FetchContext) -> Iterable[RawPayload]:
        if request["series"] == "down":
            raise ConnectorError("vendor unreachable")
        self.vendor_responses += 1
        if request["series"] == "refused":
            raise ConnectorError("vendor said no")
        yield from super().fetch(request, context)


@pytest.mark.parametrize("last", ["a", "refused"])
def test_a_run_that_never_reached_the_vendor_spends_no_daily_run(tmp_path, monkeypatch, last):
    monkeypatch.setitem(
        research_data_commands.BUILTIN_CONNECTORS, "test.counting", CountingConnector
    )
    env, client, owner = _world(tmp_path)
    path = env.state / "research-data.json"
    config = json.loads(path.read_text())

    def configure(**settings):
        entry = {"secrets": {"api_key": "credential-ref:keyed-key"}, "settings": settings}
        config["connectors"]["test.counting"] = entry
        path.unlink()
        write_private(path, json.dumps(config))

    def run(series, key):
        body = {"connector_id": "test.counting", "request": {"series": series}}
        row = _ingest(client, owner, f"p{key}", **body).json()
        return _decide(client, f"/data/ingests/{row['id']}/run", row, owner, f"r{key}")

    configure(broken=True)
    broken = run("a", 0).json()
    assert broken["status"] == "failed" and "bad operator settings" in broken["result"]["error"]
    assert broken["result"]["vendor_response_received"] is False
    configure()
    for key in (1, 2):
        down = run("down", key).json()
        assert down["status"] == "failed"
        assert down["result"]["vendor_response_received"] is False
    spent = run(last, 3)
    assert spent.status_code == 200
    assert spent.json()["result"]["vendor_response_received"] is True
    limited = run("a", 4)
    assert limited.status_code == 409 and limited.json()["detail"].startswith("ingest_rate_limited")


def test_failed_runs_without_evidence_still_count(tmp_path):
    # A connector that does not count responses, and results stored before the report did.
    env, client, owner = _world(tmp_path)
    keyed = {"connector_id": "test.keyed", "request": {"series": "boom"}}
    for key in range(3):
        row = _ingest(client, owner, f"p{key}", **keyed).json()
        ran = _decide(client, f"/data/ingests/{row['id']}/run", row, owner, f"r{key}").json()
        assert ran["result"]["vendor_response_received"] is None
    row = _ingest(client, owner, "p9", **keyed).json()
    limited = _decide(client, f"/data/ingests/{row['id']}/run", row, owner, "r9")
    assert limited.json()["detail"].startswith("ingest_rate_limited")


def test_a_cut_never_carries_part_of_a_killed_batch(tmp_path):
    env, client, owner = _world(tmp_path)
    rows = "".join(f"s{i},close,2026-01-02T21:00:00Z,{i}\n" for i in range(3))
    (tmp_path / "files" / "day.csv").write_text("entity,field,event_time,value\n" + rows)
    row = _ingest(client, owner).json()
    _decide(client, f"/data/ingests/{row['id']}/run", row, owner, "r1")
    # As if the process had been killed after the first of the three lines and a bit.
    log = tmp_path / "data" / "logs" / "local.files" / "rows.jsonl"
    first = log.read_bytes().index(b"\n") + 1
    log.write_bytes(log.read_bytes()[: first + 25])
    journal = tmp_path / "data" / "custody" / "local.files" / "ingests.jsonl"
    journal.write_bytes(journal.read_bytes().splitlines(keepends=True)[0])
    verified = client.get("/data/logs/local.files/verify", headers=owner).json()
    assert (verified["ok"], verified["entries"], verified["torn_tail_bytes"]) == (True, 1, 25)
    export = {"connector_id": "local.files", "kind": "log_export"}
    cut = _post(client, "/data/cuts", export, owner, "c1").json()
    done = _decide(client, f"/data/cuts/{cut['id']}/execute", cut, owner, "c2").json()
    assert done["status"] == "succeeded", done
    assert done["result"]["manifest"]["row_count"] == 0 and log.read_bytes() == b""
    repairs = client.get("/data/journal/local.files", headers=owner).json()["repairs"]
    assert [r["event"] for r in repairs] == ["torn_tail_repaired", "partial_batch_rolled_back"]


def test_a_legacy_journal_with_a_garbage_line_stops_neither_ingests_nor_cuts(tmp_path):
    env, client, owner = _world(tmp_path)
    row = _ingest(client, owner).json()
    _decide(client, f"/data/ingests/{row['id']}/run", row, owner, "r1")
    # v0.152.1 appended the next entry to whatever a full disk had left of the last one.
    journal = tmp_path / "data" / "custody" / "local.files" / "ingests.jsonl"
    last = journal.read_bytes().splitlines(keepends=True)[-1]
    with journal.open("ab") as handle:
        handle.write(last[:40] + last)
    (tmp_path / "files" / "day.csv").write_text(
        "entity,field,event_time,value\nnew,close,2026-01-02T21:00:00Z,7\n"
    )
    export = {"connector_id": "local.files", "kind": "log_export"}

    def cut(n):
        made = _post(client, "/data/cuts", export, owner, f"c{n}").json()
        done = _decide(client, f"/data/cuts/{made['id']}/execute", made, owner, f"x{n}").json()
        assert done["status"] == "succeeded", done
        return done["result"]["manifest"]["row_count"]

    before = cut(1)
    row = _ingest(client, owner, "p2").json()
    ran = _decide(client, f"/data/ingests/{row['id']}/run", row, owner, "r2").json()
    assert ran["status"] == "succeeded", ran
    assert ran["result"]["appended"] == 1
    assert ran["result"]["incidents"] == ["journal_unreadable_lines"]
    assert cut(2) == before + 1


def test_a_vendor_key_never_reaches_a_response_the_journal_or_the_database(tmp_path):
    env, client, owner = _world(tmp_path)
    good = _ingest(client, owner, "p1", connector_id="test.keyed", request={"series": "a"}).json()
    boom = _ingest(client, owner, "p2", connector_id="test.keyed", request={"series": "boom"})
    boom = boom.json()
    ran = _decide(client, f"/data/ingests/{good['id']}/run", good, owner, "r1").json()
    failed = _decide(client, f"/data/ingests/{boom['id']}/run", boom, owner, "r2").json()
    assert ran["status"] == "succeeded" and failed["status"] == "failed"
    assert "[redacted]" in failed["result"]["error"]
    seen = json.dumps([ran, failed, client.get("/data/requests", headers=owner).json()])
    seen += json.dumps(client.get("/data/journal/test.keyed", headers=owner).json())
    assert SECRET not in seen
    for path in (tmp_path / "data").rglob("*"):
        if path.is_file():
            assert SECRET.encode() not in path.read_bytes(), path
    database = sqlite3.connect(env.state / "tessera.sqlite3")
    dump = "\n".join(database.iterdump())
    assert SECRET not in dump


def test_owner_cuts_exports_and_sees_availability_before_submit(tmp_path):
    env, client, owner = _world(tmp_path)
    proposer = _agent(env, ["data:read", "data:propose"], "proposer")
    row = _ingest(client, owner, "p1").json()
    ran = _decide(client, f"/data/ingests/{row['id']}/run", row, owner, "r1").json()
    known = ran["result"]["payloads"][0]["retrieved_at"]
    cut = _post(
        client,
        "/data/cuts",
        {"connector_id": "local.files", "as_of": "2099-01-01T00:00:00Z"},
        proposer,
        "c1",
    )
    assert cut.status_code == 201, cut.text
    cut = cut.json()
    assert client.get(f"/data/cuts/{cut['id']}/export", headers=proposer).status_code == 409
    executed = _decide(client, f"/data/cuts/{cut['id']}/execute", cut, owner, "x1").json()
    assert executed["status"] == "succeeded", executed
    assert executed["result"]["available_at"] == "2099-01-01T00:00:00Z"
    exported = client.get(f"/data/cuts/{cut['id']}/export", headers=proposer).json()
    assert [f["relative_path"] for f in exported["files"]] == [
        "dated-rows.json",
        "dated-rows.jsonl",
    ]
    availability = client.get(f"/data/cuts/{cut['id']}/availability", headers=proposer).json()
    assert availability["log_head_in_current_log"] is True
    full = _post(
        client, "/data/cuts", {"connector_id": "local.files", "kind": "log_export"}, owner, "c2"
    ).json()
    done = _decide(client, f"/data/cuts/{full['id']}/execute", full, owner, "x2").json()
    assert done["result"]["available_at"] == known


def test_the_availability_dry_run_reports_admission_codes(tmp_path):
    from campaign_runner_harness import World
    from test_campaign_code_receipts import _grants_to, _spec, _stage

    world = World(tmp_path)
    _grants_to(world)
    world_env = world.env
    client = TestClient(create_app(world_env.state), raise_server_exceptions=False)
    name, value = (world_env.state / "owner.header").read_text().strip().split(": ", 1)
    owner = {name: value, "X-Tessera-Automation": DESKTOP_OWNER_LABEL}
    world_env.execute(
        "INSERT INTO snapshot_files (snapshot_id, relative_path, content) VALUES (?, ?, ?)",
        world_env.snapshot_id,
        "dataset-manifest.json",
        b'{"available_at": "2026-02-01T00:00:00Z"}',
    )
    spec = _spec(world_env, _stage(world_env))
    early = _post(
        client,
        "/data/availability-check",
        {"spec": spec | {"as_of": "2026-01-01T00:00:00Z"}},
        owner,
        "a1",
    )
    assert early.status_code == 200, early.text
    assert early.json() == {
        "admitted": False,
        "strict": False,
        "code": "input_not_yet_available",
        "detail": early.json()["detail"],
    }
    late = _post(
        client,
        "/data/availability-check",
        {"spec": spec | {"as_of": "2026-03-01T00:00:00Z"}},
        owner,
        "a2",
    ).json()
    assert late["admitted"] is True
    shown = client.get(
        f"/data/snapshots/{world_env.snapshot_id}/availability", headers=owner
    ).json()
    assert shown["available_at"] == "2026-02-01T00:00:00Z"


def test_unconfigured_data_lists_but_runs_nothing(tmp_path):
    _env, client, owner = _world(tmp_path, configure=False)
    listed = client.get("/data/connectors", headers=owner).json()
    assert listed["configured"] is False
    row = _ingest(client, owner, "p1").json()
    refused = _decide(client, f"/data/ingests/{row['id']}/run", row, owner, "r1")
    assert refused.json()["detail"].startswith("data_not_configured")


def test_withdraw_and_reject_close_a_proposal(tmp_path):
    env, client, owner = _world(tmp_path)
    proposer = _agent(env, ["data:read", "data:propose"], "proposer")
    mine = _ingest(client, proposer, "p1").json()
    other = _ingest(client, proposer, "p2").json()
    withdrawn = _decide(client, f"/data/requests/{mine['id']}/withdraw", mine, proposer, "w1")
    assert withdrawn.json()["approval_class"] == "withdrawn"
    assert (
        _decide(client, f"/data/requests/{other['id']}/reject", other, proposer, "j1").status_code
        == 403
    )
    rejected = _decide(client, f"/data/requests/{other['id']}/reject", other, owner, "j2").json()
    assert rejected["status"] == "rejected"


def test_mcp_data_tools_read_and_propose_but_never_run(tmp_path):
    import asyncio

    import httpx

    from tessera_mcp.client import ControlClient
    from tessera_mcp.config import Config
    from tessera_mcp.data_tools import DATA_TOOL_SCOPES
    from tessera_mcp.server import create_server

    env, client, owner = _world(tmp_path)
    _agent(env, ["data:read", "data:propose"], "mcp")
    reference = tmp_path / "agent.token"
    reference.write_text("synthetic-mcp-token-" + "x" * 30)
    reference.chmod(0o600)
    control = ControlClient(
        Config("http://127.0.0.1:8765", reference, env.project["id"], "planner.local"),
        httpx.ASGITransport(app=create_app(env.state)),
    )
    ours = set(DATA_TOOL_SCOPES)
    default = {t.name for t in asyncio.run(create_server(control).list_tools())}
    assert not default & ours
    server = create_server(control, data_actions=frozenset(DATA_TOOL_SCOPES.values()))
    names = {t.name for t in asyncio.run(server.list_tools())} & ours
    assert names == ours
    assert not {n for n in names if any(w in n for w in ("run", "execute", "reject", "approve"))}
    read_only = create_server(control, data_actions=frozenset({"data:read"}))
    assert not {
        t.name
        for t in asyncio.run(read_only.list_tools())
        if "propose" in t.name and t.name in ours
    }

    def call(name, arguments):
        result = asyncio.run(server.call_tool(name, arguments))
        return result[1] if isinstance(result, tuple) else result

    listed = call("tessera_data_connectors", {})
    assert "local.files" in {c["connector_id"] for c in listed["connectors"]}
    proposed = call(
        "tessera_data_propose_ingest",
        {
            "connector_id": "local.files",
            "request": {"paths": ["day.csv"]},
            "window_start": "2026-01-02",
            "window_end": "2026-01-02",
            "idempotency_key": "m1",
        },
    )
    assert proposed["status"] == "proposed"
    shown = call("tessera_data_request", {"request_id": proposed["id"]})
    assert shown["request_digest"] == proposed["request_digest"]
    path = f"/data/ingests/{proposed['id']}/run"
    assert _decide(client, path, proposed, owner, "r1").json()["status"] == "succeeded"
    assert call("tessera_data_verify_log", {"connector_id": "local.files"})["ok"] is True
    journal = call("tessera_data_journal", {"connector_id": "local.files"})
    assert len(journal["ingests"]) == 1
    cut = call(
        "tessera_data_propose_cut",
        {"connector_id": "local.files", "as_of": "2099-01-01T00:00:00Z", "idempotency_key": "m2"},
    )
    withdrawn = call(
        "tessera_data_withdraw",
        {
            "request_id": cut["id"],
            "expected_request_digest": cut["request_digest"],
            "idempotency_key": "m3",
        },
    )
    assert withdrawn["approval_class"] == "withdrawn"
    assert call("tessera_data_requests", {"kind": "cut"})["requests"][0]["status"] == "rejected"


def _cli(client, argv, capsys):
    from tessera_control.agent_research_review import LocalTransport
    from tessera_control.cli import parser
    from tessera_control.research_owner_cli import run_research_owner

    class Through(LocalTransport):
        def __call__(self, method, path, body=None, key=None):
            response = client.request(method, path, headers=self.request_headers(key), json=body)
            return response.status_code, response.json()

    code = run_research_owner(parser().parse_args(argv), transport_factory=Through)
    return code, json.loads(capsys.readouterr().out)


def test_owner_cli_proposes_runs_cuts_and_reads(tmp_path, capsys):
    env, client, _owner = _world(tmp_path)
    header = ["--owner-header", str(env.state / "owner.header")]
    code, listed = _cli(client, ["data", "connectors", *header], capsys)
    assert code == 0 and listed["configured"] is True
    code, proposed = _cli(
        client,
        [
            "data",
            "propose-ingest",
            "local.files",
            "--request-json",
            '{"paths": ["day.csv"]}',
            "--start",
            "2026-01-02",
            "--end",
            "2026-01-02",
            *header,
        ],
        capsys,
    )
    assert code == 0, proposed
    run = ["data", "run", proposed["id"], *header]
    code, stale = _cli(client, [*run, "--expected-request-digest", "0" * 64], capsys)
    assert code == 1 and stale["body"]["detail"].startswith("data_request_digest_stale")
    code, ran = _cli(
        client, [*run, "--expected-request-digest", proposed["request_digest"]], capsys
    )
    assert code == 0 and ran["status"] == "succeeded", ran
    assert ran["decided_by"] and ran["approval_class"].startswith("owner")
    code, verified = _cli(client, ["data", "verify", "local.files", *header], capsys)
    assert code == 0 and verified["ok"] is True
    code, journal = _cli(client, ["data", "journal", "local.files", *header], capsys)
    assert code == 0 and len(journal["ingests"]) == 1
    code, cut = _cli(
        client,
        ["data", "propose-cut", "local.files", "--as-of", "2099-01-01T00:00:00Z", *header],
        capsys,
    )
    assert code == 0, cut
    code, executed = _cli(
        client,
        ["data", "execute", cut["id"], "--expected-request-digest", cut["request_digest"], *header],
        capsys,
    )
    assert code == 0 and executed["status"] == "succeeded", executed
    code, shown = _cli(client, ["data", "availability", cut["id"], *header], capsys)
    assert code == 0 and shown["available_at"] == "2099-01-01T00:00:00Z"
    code, exported = _cli(client, ["data", "export", cut["id"], *header], capsys)
    assert code == 0 and len(exported["files"]) == 2
    code, rows = _cli(client, ["data", "requests", "--kind", "cut", *header], capsys)
    assert code == 0 and [r["id"] for r in rows["requests"]] == [cut["id"]]
    as_of = ["--as-of", "2099-01-01T00:00:00Z"]
    code, bounded = _cli(
        client,
        ["data", "propose-cut", "local.files", *as_of, "--event-bound", "2026-01-03", *header],
        capsys,
    )
    assert code == 0 and bounded["request"]["event_bound"] == "2026-01-03", bounded
    assert "event_floor" not in bounded["request"]
    floored = [*as_of, "--event-bound", "2026-01-03", "--event-floor", "2026-01-02"]
    code, both = _cli(client, ["data", "propose-cut", "local.files", *floored, *header], capsys)
    assert code == 0 and both["request"]["event_floor"] == "2026-01-02", both
