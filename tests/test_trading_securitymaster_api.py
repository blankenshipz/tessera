"""Security master on the control API, MCP and CLI: agents read and propose; the owner decides.

The router is mounted on a real control app (``create_app``) the way core's
``trading_plugins`` hook does, with real owner and agent credentials. EDGAR is mocked;
nothing touches the network.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import tomllib
from importlib.metadata import EntryPoint

import httpx
import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient
from secmaster_fixture import FILERS, ROOT, USER_AGENT, Clock, edgar_transport, write_library
from tessera_trading_securitymaster import (
    DEFAULT_POLICY,
    EDGAR_CONNECTOR_ID,
    VENDOR_CONNECTOR_ID,
    EdgarFilingsConnector,
    VendorLifecycleConnector,
    owner_decisions,
)
from tessera_trading_securitymaster import (
    service as service_module,
)
from tessera_trading_securitymaster.api import PREFIX, build_router
from tessera_trading_securitymaster.manifest import MANIFEST_PATH, build_manifest
from tessera_trading_securitymaster.mcp_tools import (
    SECMASTER_TOOL_SCOPES,
    register_secmaster_tools,
)

from tessera_control import research_modules, trading_plugins
from tessera_control.api import create_app
from tessera_control.approval_trust import DESKTOP_OWNER_LABEL
from tessera_control.dated_data_store import LocalDatedDataStorage
from tessera_control.research_data_config import write_private

PACKAGE = "tessera-trading-securitymaster"


@pytest.fixture
def trading(monkeypatch):
    state = {"on": True}
    monkeypatch.setattr(
        research_modules, "module_ids", lambda: ("tessera.trading",) if state["on"] else ()
    )
    return state


def _factory(cid, settings):
    if cid == VENDOR_CONNECTOR_ID:
        return VendorLifecycleConnector(local_root=settings["local_root"])
    return EdgarFilingsConnector(
        user_agent=settings["user_agent"],
        sleep=lambda s: None,
        client=httpx.Client(transport=edgar_transport()),
    )


def _world(tmp_path, monkeypatch):
    env = Env(tmp_path)
    lib = write_library(tmp_path / "lib")
    config = {
        "data_root": str(tmp_path / "data"),
        "connectors": {
            VENDOR_CONNECTOR_ID: {"settings": {"local_root": str(lib)}},
            EDGAR_CONNECTOR_ID: {"settings": {"user_agent": USER_AGENT}},
        },
    }
    write_private(env.state / "research-data.json", json.dumps(config))
    monkeypatch.setattr(service_module, "_default_factory", _factory)
    app = create_app(env.state)
    app.include_router(build_router())
    client = TestClient(app, raise_server_exceptions=False)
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
    return client.post(PREFIX + path, headers=headers | {"Idempotency-Key": key}, json=body)


def test_agents_read_and_propose_only_the_owner_builds_and_decides(tmp_path, monkeypatch, trading):
    env, client, owner = _world(tmp_path, monkeypatch)
    reader = _agent(env, ["data:read"], "reader")
    proposer = _agent(env, ["data:read", "data:propose"], "proposer")
    status = client.get(PREFIX + "/status", headers=reader)
    assert status.status_code == 200, status.text
    assert status.json()["coverage"]["securities"] == 0 and status.json()["cursor"]
    body = {"vendor": {}, "edgar": {"ciks": sorted(FILERS), "documents": True}}
    assert _post(client, "/builds", body, reader, "b0").status_code == 403
    proposed = _post(client, "/builds", body, proposer, "b1")
    assert proposed.status_code == 201, proposed.text
    row = proposed.json()
    run = f"/builds/{row['id']}/run"
    assert _post(client, run, {"expected_digest": row["digest"]}, proposer, "r0").status_code == 403
    stale = _post(client, run, {"expected_digest": "0" * 64}, owner, "r1")
    assert stale.status_code == 409 and stale.json()["code"] == "proposal_digest_stale"
    ran = _post(client, run, {"expected_digest": row["digest"]}, owner, "r2")
    assert ran.status_code == 200, ran.text
    assert ran.json()["status"] == "succeeded"
    before = client.get(
        f"{PREFIX}/securities/"
        + client.get(
            PREFIX + "/resolve", headers=reader, params={"ticker": "CASHT", "on": "2010-01-04"}
        ).json()["matches"][0]["security_id"]
        + "/final-return",
        headers=reader,
        params={"policy_ref": DEFAULT_POLICY.ref},
    ).json()
    assert before["basis"] == "identity_check_missing" and before["final_return"] is None
    # The owner runs the identity check (CLI only); then numbers flow.
    owner_service = service_module.SecmasterService(
        LocalDatedDataStorage(tmp_path / "data"), settings=lambda cid: {}
    )
    owner_service.identity_check(by="owner")
    universe = client.get(PREFIX + "/universe", params={"on": "2010-01-04"}, headers=reader)
    assert universe.json()["count"] == 6
    cursor = universe.json()["cursor"]
    pinned = client.get(
        PREFIX + "/universe", headers=reader, params={"on": "2010-01-04", "as_of_cursor": cursor}
    )
    assert pinned.json() == universe.json()
    resolved = client.get(
        PREFIX + "/resolve", headers=reader, params={"ticker": "CASHT", "on": "2010-01-04"}
    ).json()
    sid = resolved["matches"][0]["security_id"]
    no_ref = client.get(f"{PREFIX}/securities/{sid}/final-return", headers=reader)
    assert no_ref.status_code == 409 and no_ref.json()["code"] == "policy_ref_required"
    final = client.get(
        f"{PREFIX}/securities/{sid}/final-return",
        headers=reader,
        params={"policy_ref": DEFAULT_POLICY.ref},
    ).json()
    assert final["basis"] == "deal_cash" and final["final_return"] == pytest.approx(0.08)
    bad = client.get(
        f"{PREFIX}/securities/{sid}/final-return",
        headers=reader,
        params={"policy_ref": "textbook-default@" + "0" * 64},
    )
    assert bad.status_code == 409 and bad.json()["code"] == "policy_digest_mismatch"
    missing = client.get(f"{PREFIX}/securities/sm_{'0' * 16}", headers=reader)
    assert missing.status_code == 404 and missing.json()["code"] == "security_unknown"
    moved = client.get(
        PREFIX + "/universe",
        headers=reader,
        params={"on": "2010-01-04", "as_of_cursor": "rev_" + "0" * 32},
    )
    assert moved.status_code == 409 and moved.json()["code"] == "cursor_moved"
    # A resolution: the agent proposes, the owner approves the exact digest.
    queue = client.get(PREFIX + "/review", headers=reader).json()["items"]
    item = next(i for i in queue if i["kind"] == "delisting")
    proposal = _post(
        client,
        f"/review/{item['item_id']}/proposals",
        {"values": {"reason": "bankruptcy_or_for_cause"}},
        proposer,
        "p1",
    ).json()
    resolve = f"/resolutions/{proposal['id']}/approve"
    assert (
        _post(client, resolve, {"expected_digest": proposal["digest"]}, proposer, "a0").status_code
        == 403
    )
    approved = _post(client, resolve, {"expected_digest": proposal["digest"]}, owner, "a1")
    assert approved.status_code == 200, approved.text
    after = client.get(PREFIX + "/review", headers=reader).json()["items"]
    assert item["item_id"] not in {i["item_id"] for i in after}
    # A policy: proposed by the agent, approved by the owner only.
    policy = _post(
        client,
        "/policies",
        {"policy": {"policy_id": "total-loss", "performance_return": -1.0}},
        proposer,
        "pp",
    ).json()
    path = f"/policies/{policy['id']}/approve"
    assert (
        _post(client, path, {"expected_digest": policy["digest"]}, proposer, "x0").status_code
        == 403
    )
    done = _post(client, path, {"expected_digest": policy["digest"]}, owner, "x1").json()
    current = client.get(PREFIX + "/policies", headers=reader).json()["current_ref"]
    assert current == done["policy_ref"]
    # Withdraw is the proposer's; reject is the owner's.
    extra = _post(client, "/builds", {"vendor": {}}, proposer, "b2").json()
    assert (
        _post(
            client,
            f"/proposals/{extra['id']}/reject",
            {"expected_digest": extra["digest"]},
            proposer,
            "j0",
        ).status_code
        == 403
    )
    gone = _post(
        client,
        f"/proposals/{extra['id']}/withdraw",
        {"expected_digest": extra["digest"]},
        proposer,
        "w1",
    )
    assert gone.json()["status"] == "withdrawn"


def test_routes_refuse_when_the_trading_module_is_off(tmp_path, monkeypatch, trading):
    env, client, owner = _world(tmp_path, monkeypatch)
    reader = _agent(env, ["data:read"], "reader")
    trading["on"] = False
    response = client.get(PREFIX + "/status", headers=reader)
    assert response.status_code == 409 and response.json()["code"] == "trading_module_disabled"
    built = _post(client, "/builds", {"vendor": {}}, owner, "k")
    assert built.json()["code"] == "trading_module_disabled"


# -- manifest -----------------------------------------------------------------------------


def test_static_manifest_matches_the_routes_and_tools():
    static = json.loads(MANIFEST_PATH.read_text())
    assert static == build_manifest()
    tools = {t["name"]: t for t in static["tools"]}
    assert len(tools) == len(build_router().routes)
    owner = {n for n, t in tools.items() if t["permission"] == "owner"}
    assert owner == {
        f"tessera_trading_secmaster_{n}"
        for n in (
            "run_build",
            "approve_policy",
            "resolve_item",
            "approve_resolution",
            "reject",
            "reconcile_delegated",
        )
    }
    assert all(not tools[n]["loop_callable"] and tools[n]["mcp_tool"] is None for n in owner)
    listed = {t["mcp_tool"] for t in tools.values() if t["mcp_tool"]}
    assert listed == set(SECMASTER_TOOL_SCOPES)
    for tool in tools.values():
        assert tool["data_class_out"] == "private_derived"
        assert tool["mutates"] == (tool["method"] == "POST")


# -- MCP --------------------------------------------------------------------------------


class _Server:
    def __init__(self):
        self.tools = {}

    def tool(self, annotations=None):
        def register(fn):
            self.tools[fn.__name__] = (fn, annotations)
            return fn

        return register


class _Client:
    def __init__(self):
        self.calls = []

    async def research_get(self, path, as_of_cursor=None, query=None):
        self.calls.append(("GET", path, as_of_cursor, query))
        return {"ok": True}

    async def research_post(self, path, body, key):
        self.calls.append(("POST", path, body, key))
        return {"ok": True}


def test_mcp_tools_read_and_propose_but_never_decide(trading):
    server, client = _Server(), _Client()
    names = register_secmaster_tools(server, client)
    assert set(names) == set(server.tools) == set(SECMASTER_TOOL_SCOPES)
    for forbidden in ("run", "approve", "resolve_item", "reject"):
        assert not any(forbidden in n for n in names)
    reads = [n for n, (_, a) in server.tools.items() if a.readOnlyHint]
    assert {SECMASTER_TOOL_SCOPES[n] for n in reads} == {"data:read"}
    only_read = register_secmaster_tools(_Server(), client, frozenset({"data:read"}))
    assert all(SECMASTER_TOOL_SCOPES[n] == "data:read" for n in only_read)
    fn = server.tools["tessera_trading_secmaster_final_return"][0]
    asyncio.run(fn("sm_" + "1" * 16, as_of="2026-01-01T00:00:00Z"))
    method, path, _cursor, query = client.calls[-1]
    assert path == f"{PREFIX}/securities/sm_{'1' * 16}/final-return"
    assert query == {"as_of": "2026-01-01T00:00:00Z", "policy_ref": None}
    propose = server.tools["tessera_trading_secmaster_propose_build"][0]
    asyncio.run(propose("key-1", vendor={}))
    assert client.calls[-1] == ("POST", f"{PREFIX}/builds", {"vendor": {}}, "key-1")
    trading["on"] = False
    assert register_secmaster_tools(_Server(), client) == []


# -- CLI --------------------------------------------------------------------------------


def test_cli_builds_and_reads_as_the_local_owner(tmp_path, monkeypatch, trading, capsys):
    env, _client, _owner = _world(tmp_path, monkeypatch)
    from tessera_trading_securitymaster import cli

    monkeypatch.setattr(research_modules, "configure_modules", lambda **_: None)
    state = str(env.state)
    ciks = [arg for cik in sorted(FILERS) for arg in ("--edgar-cik", str(cik))]
    assert (
        cli.main(["secmaster", "--state-dir", state, "build", "--vendor", *ciks, "--documents"])
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "succeeded"
    assert cli.main(["secmaster", "--state-dir", state, "universe", "--on", "2010-01-04"]) == 0
    assert json.loads(capsys.readouterr().out)["count"] == 6
    assert (
        cli.main(
            ["secmaster", "--state-dir", state, "events", "--ticker", "ABC", "--on", "2007-01-02"]
        )
        == 0
    )
    match = json.loads(capsys.readouterr().out)["matches"][0]
    assert cli.main(["secmaster", "--state-dir", state, "events", match["security_id"]]) == 0
    events = json.loads(capsys.readouterr().out)["events"]
    assert events[-1]["details"]["reason"] == "voluntary"
    assert cli.main(["secmaster", "--state-dir", state, "review"]) == 0
    queue = json.loads(capsys.readouterr().out)["items"]
    assert (
        cli.main(
            [
                "secmaster",
                "--state-dir",
                state,
                "review",
                "resolve",
                queue[0]["item_id"],
                "--set",
                "accepted=true",
                "--rationale",
                "checked",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert cli.main(["secmaster", "--state-dir", state, "status"]) == 0
    assert json.loads(capsys.readouterr().out)["coverage"]["delistings"] == 6
    trading["on"] = False
    with pytest.raises(SystemExit, match="trading_module_disabled"):
        cli.main(["secmaster", "--state-dir", state, "status"])
    _ = Clock  # fixture clock unused here: the CLI uses the wall clock


def test_every_route_refuses_when_the_trading_module_is_off(tmp_path, monkeypatch, trading):
    """Review F-m3: the gate is router-level, so no route (present or added later) is open."""
    env, client, owner = _world(tmp_path, monkeypatch)
    trading["on"] = False
    routes = [r for r in build_router().routes if r.path.startswith(PREFIX)]
    assert len(routes) == len(build_router().routes) >= 19
    for route in routes:
        path = route.path
        for name in ("security_id", "proposal_id", "item_id"):
            path = path.replace("{" + name + "}", "x")
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            headers = owner | ({"Idempotency-Key": "off"} if method == "POST" else {})
            response = client.request(
                method, path, headers=headers, json={} if method == "POST" else None
            )
            assert response.status_code == 409, (method, route.path, response.status_code)
            assert response.json()["code"] == "trading_module_disabled", (method, route.path)


def test_final_return_takes_a_plan_pin_digest_and_a_locked_plan_overrides_the_caller(
    tmp_path, monkeypatch, trading
):
    """Change 4, D-1 and re-review M2: the API cannot choose a policy or accept_assumed freely
    once the Trading module has a locked plan."""
    from tessera_trading_securitymaster import api as api_module

    env, client, owner = _world(tmp_path, monkeypatch)
    reader = _agent(env, ["data:read", "data:propose"], "reader")
    proposed = _post(client, "/builds", {"vendor": {}}, reader, "b1").json()
    ran = _post(
        client, f"/builds/{proposed['id']}/run", {"expected_digest": proposed["digest"]}, owner, "r"
    )
    assert ran.status_code == 200, ran.text
    sid = client.get(
        PREFIX + "/resolve", headers=reader, params={"ticker": "CASHT", "on": "2010-01-04"}
    ).json()["matches"][0]["security_id"]
    path = f"{PREFIX}/securities/{sid}/final-return"
    synthetic = hashlib.sha256(b"synthetic-policy").hexdigest()

    unpinned = client.get(path, headers=reader, params={"plan_pin_digest": synthetic})
    assert unpinned.status_code == 409 and unpinned.json()["code"] == "policy_unpinned"
    default = client.get(path, headers=reader, params={"plan_pin_digest": DEFAULT_POLICY.digest})
    assert default.json()["code"] == "policy_is_resolver_default"
    malformed = client.get(path, headers=reader, params={"plan_pin_digest": "not-a-digest"})
    assert malformed.status_code == 422
    diagnostic = client.get(path, headers=reader, params={"policy_ref": DEFAULT_POLICY.ref})
    assert diagnostic.json()["diagnostic_only"] is True and diagnostic.json()["experimental"]

    pin = {"policy_digest": synthetic, "accept_assumed": False}
    monkeypatch.setattr(api_module, "locked_plan_pin", lambda _path: pin)
    chosen = client.get(path, headers=reader, params={"policy_ref": DEFAULT_POLICY.ref})
    assert chosen.status_code == 409 and chosen.json()["code"] == "policy_digest_mismatch"
    accepting = client.get(
        path, headers=reader, params={"plan_pin_digest": synthetic, "accept_assumed": True}
    )
    assert accepting.json()["code"] == "accept_assumed_not_planned"
    bound = client.get(path, headers=reader)
    assert bound.status_code == 409 and bound.json()["code"] == "policy_unpinned"


# -- the owner inbox, through the real entry point -----------------------------------------------


@pytest.fixture
def entry_point(monkeypatch):
    """The router entry points this package's pyproject declares, loaded by core's own loader."""
    project = tomllib.loads((ROOT / "packages" / PACKAGE / "pyproject.toml").read_text("utf-8"))
    declared = project["project"]["entry-points"]

    def entries(group):
        return [EntryPoint(name, value, group) for name, value in declared.get(group, {}).items()]

    monkeypatch.setattr(trading_plugins, "_entry_points", entries)
    monkeypatch.delenv(trading_plugins.DISABLE_ENV, raising=False)


def test_the_router_entry_point_carries_the_owner_decision_source(entry_point):
    (plugin,) = trading_plugins.load_plugins(trading_plugins.ROUTERS_GROUP)
    assert plugin.plugin is build_router
    source = build_router.owner_decision_source
    assert isinstance(source, trading_plugins.OwnerDecisionSource)
    assert trading_plugins.owner_decision_sources() == ((source,), ())
    served = {(method, route.path) for route in build_router().routes for method in route.methods}
    used = {("GET", owner_decisions._LIST), ("POST", owner_decisions._REJECT)}
    used |= {("POST", path) for path in owner_decisions._APPROVE.values()}
    assert {(method, PREFIX + path) for method, path in used} <= served


def test_this_package_without_its_source_is_reported_as_out_of_date(entry_point, monkeypatch):
    monkeypatch.delattr(build_router, "owner_decision_source")
    sources, (problem,) = trading_plugins.owner_decision_sources()
    assert sources == () and "has owner decisions" in problem


def test_the_owner_lists_and_decides_real_proposals_in_the_inbox(
    tmp_path, monkeypatch, trading, entry_point
):
    env, client, owner = _world(tmp_path, monkeypatch)
    proposer = _agent(env, ["data:read", "data:propose"], "proposer")

    def waiting():
        params = {"kind": "trading_data_decision"}
        listed = client.get("/inbox", headers=owner, params=params).json()
        assert listed["sources_unavailable"] == []
        return {item["subject"]["id"]: item for item in listed["items"]}

    def decide(item, action, headers, key):
        body = {
            "action": action,
            "subject_digest": item["subject_digest"],
            "expected_revision": item["revision"],
        }
        path = f"/inbox/{item['item_id']}/decide"
        return client.post(path, headers=headers | {"Idempotency-Key": key}, json=body)

    def propose(name, loss):
        policy = {"policy": {"policy_id": name, "performance_return": loss}}
        answer = _post(client, "/policies", policy, proposer, name)
        assert answer.status_code == 201, answer.text
        return answer.json()

    approved, rejected = propose("total-loss", -1.0), propose("half-loss", -0.5)
    build = _post(client, "/builds", {"vendor": {}}, proposer, "build").json()
    items = waiting()
    assert set(items) == {approved["id"], rejected["id"], build["id"]}
    item = items[approved["id"]]
    assert item["item_id"] == f"trading_data_decision:{approved['id']}"
    assert item["subject"]["kind"] == "security_master_policy"
    assert decide(item, "approve", proposer, "agent").status_code == 403
    assert set(waiting()) == set(items)

    done = decide(item, "approve", owner, "one")
    assert done.status_code == 200, done.text
    current = client.get(PREFIX + "/policies", headers=owner).json()["current_ref"]
    assert done.json()["result"]["policy_ref"] == current
    assert decide(item, "approve", owner, "one").json() == done.json()
    assert decide(items[rejected["id"]], "reject", owner, "two").status_code == 200
    ran = decide(items[build["id"]], "approve", owner, "three")
    assert ran.status_code == 200 and ran.json()["result"]["status"] == "succeeded", ran.text
    assert waiting() == {}
