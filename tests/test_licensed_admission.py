"""Licensed-input admission (the hard gate) and its owner-approved policies."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from campaign_fixture import Env
from fake_r2 import FakeS3
from fastapi.testclient import TestClient
from platform_storage_fixture import backends_config, profile, registry, write_backends

from tessera_control.api import create_app
from tessera_control.approval_trust import DESKTOP_OWNER_LABEL
from tessera_control.licensed_admission import (
    LICENSED_REFUSAL_CODES,
    LicensedAdmissionRefused,
    admission_gate,
    evaluate,
)
from tessera_control.licensed_admission_manifest import known_refusal_codes, manifest_entries
from tessera_control.licensed_admission_manifest import render as render_manifest
from tessera_control.storage_publish import StoragePublisher
from tessera_control.store import _connect

ROOT = Path(__file__).resolve().parents[1]
POLICY = {
    "licence_label": "vendor-x",
    "allowed_providers": ["backblaze-b2"],
    "allowed_regions": ["us-west-004"],
    "max_cloud_copies": 1,
    "on_cancel": "delete",
    "max_lock_days": 365,
}
REQUEST = {
    "retention_class": "dated_licensed",
    "data_class": "licensed",
    "licence_label": "vendor-x",
    "profile_id": "b2-private-primary",
    "sha256": "a" * 64,
}


def _profile(**over):
    data = profile(**over)
    data["lock"] = SimpleNamespace(**data["lock"])
    return SimpleNamespace(**data)


# -- the pure decision -------------------------------------------------------------------------


def test_an_allowed_placement_returns_its_terms():
    decision = evaluate(REQUEST, POLICY, _profile(), set())
    assert decision == {"lock_mode": "governance", "retain_until_cap": None, "on_cancel": "delete"}


@pytest.mark.parametrize(
    ("request_change", "profile_change", "policy_change", "copies", "code"),
    [
        ({"retention_class": "dated_record"}, {}, {}, set(), "data_class_not_allowed"),
        ({"data_class": "public"}, {}, {}, set(), "data_class_not_allowed"),
        ({}, {"provider_label": "cloudflare-r2"}, {}, set(), "backend_not_allowed"),
        ({}, {"region": "eu-central-003"}, {}, set(), "region_not_allowed"),
        ({}, {"audience": "shared"}, {}, set(), "destination_shared_or_public"),
        ({}, {"audience": "public"}, {}, set(), "destination_shared_or_public"),
        ({}, {"endpoint_host": "storage.salad.example"}, {}, set(), "destination_salad"),
        ({}, {"cloud": "salad"}, {}, set(), "destination_salad"),
        (
            {},
            {"lock": {"mode": "compliance", "retain_days": 30}},
            {},
            set(),
            "compliance_lock_forbidden",
        ),
        ({}, {}, {"max_lock_days": 30}, set(), "lock_outlasts_licence"),
        ({}, {}, {}, {"s3-compatible-v1/r2-private-replica"}, "cloud_copies_exceeded"),
    ],
)
def test_every_refusal_is_typed(request_change, profile_change, policy_change, copies, code):
    with pytest.raises(LicensedAdmissionRefused) as refused:
        evaluate(
            REQUEST | request_change, POLICY | policy_change, _profile(**profile_change), copies
        )
    assert refused.value.code == code and str(refused.value).startswith(code + ": ")
    assert code in LICENSED_REFUSAL_CODES


def test_the_same_copy_again_does_not_count_twice_and_no_lock_needs_no_lock_days():
    evaluate(REQUEST, POLICY, _profile(), {"s3-compatible-v1/b2-private-primary"})
    evaluate(REQUEST, POLICY | {"max_lock_days": 0}, _profile(lock={"mode": "none"}), set())


# -- the API: agents read and propose; only the owner approves ----------------------------------


def _world(tmp_path):
    env = Env(tmp_path)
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


def _decide(client, row, verb, headers, key):
    body = {"expected_policy_digest": row["policy_digest"]}
    return _post(client, f"/data/licence-policies/{row['policy_id']}/{verb}", body, headers, key)


def test_agents_propose_and_only_the_owner_approves(tmp_path):
    env, client, owner = _world(tmp_path)
    reader = _agent(env, ["data:read"], "reader")
    proposer = _agent(env, ["data:read", "data:propose"], "proposer")
    assert _post(client, "/data/licence-policies", POLICY, reader, "p0").status_code == 403
    proposed = _post(client, "/data/licence-policies", POLICY, proposer, "p1")
    assert proposed.status_code == 201, proposed.text
    row = proposed.json()
    assert row["status"] == "proposed" and row["version"] == 1 and row["policy"] == POLICY
    assert _decide(client, row, "approve", proposer, "a0").status_code == 403
    assert _decide(client, row, "reject", proposer, "a1").status_code == 403
    stale = _post(
        client,
        f"/data/licence-policies/{row['policy_id']}/approve",
        {"expected_policy_digest": "0" * 64},
        owner,
        "a2",
    )
    assert stale.status_code == 409 and stale.json()["code"] == "licence_policy_digest_stale"
    approved = _decide(client, row, "approve", owner, "a3")
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"
    again = _decide(client, row, "approve", owner, "a4")
    assert again.json()["code"] == "licence_policy_not_pending"
    second = _post(
        client, "/data/licence-policies", POLICY | {"max_cloud_copies": 2}, proposer, "p2"
    )
    assert second.json()["version"] == 2
    _decide(client, second.json(), "approve", owner, "a5")
    listed = client.get("/data/licence-policies", headers=reader).json()["policies"]
    assert [(p["version"], p["status"]) for p in listed] == [(1, "superseded"), (2, "approved")]
    third = _post(client, "/data/licence-policies", POLICY, proposer, "p3").json()
    withdrawn = _decide(client, third, "withdraw", proposer, "w1")
    assert withdrawn.json()["status"] == "withdrawn"
    one = client.get(f"/data/licence-policies/{third['policy_id']}", headers=reader).json()
    assert one["approval_class"] == "withdrawn"


def test_invalid_and_reserved_policies_are_refused(tmp_path):
    env, client, _owner = _world(tmp_path)
    proposer = _agent(env, ["data:read", "data:propose"], "proposer")
    bad = _post(client, "/data/licence-policies", POLICY | {"max_cloud_copies": 0}, proposer, "p1")
    assert bad.status_code == 422
    extra = _post(client, "/data/licence-policies", POLICY | {"bucket": "b"}, proposer, "p2")
    assert extra.status_code == 422
    reserved = _post(
        client, "/data/licence-policies", POLICY | {"licence_label": "unlabelled"}, proposer, "p3"
    )
    assert reserved.json()["code"] == "licence_policy_label_reserved"


# -- the gate in front of the publisher -----------------------------------------------------------


def _licensed(publisher, content, profile_id=None):
    return publisher.publish(
        io.BytesIO(content),
        sha256=hashlib.sha256(content).hexdigest(),
        size=len(content),
        project_id="dated-data",
        retention_class="dated_licensed",
        object_role="raw",
        logical_scope="dated:vendor.x",
        logical_name="raw/one",
        data_class="licensed",
        licence_label="vendor-x",
        profile_id=profile_id,
    )


def test_the_gate_fails_closed_until_the_owner_approves(tmp_path):
    env, client, owner = _world(tmp_path)
    proposer = _agent(env, ["data:read", "data:propose"], "proposer")
    config = backends_config(
        **{
            "b2-private-primary": profile(),
            "r2-private-replica": profile(provider_label="backblaze-b2", prefix="replica"),
        }
    )
    write_backends(env.state, config)
    fake = FakeS3()
    publisher = StoragePublisher(
        env.state, registry(env.state, fake), admission=admission_gate(env.state)
    )
    content = b"licensed vendor bytes"
    with pytest.raises(LicensedAdmissionRefused, match="licence_policy_missing"):
        _licensed(publisher, content)
    row = _post(client, "/data/licence-policies", POLICY, proposer, "p1").json()
    with pytest.raises(LicensedAdmissionRefused, match="licence_policy_not_approved"):
        _licensed(publisher, content)
    assert fake.keys() == [] and publisher.find("dated:vendor.x") == []
    _decide(client, row, "approve", owner, "a1")
    ref = _licensed(publisher, content)
    assert ref.state == "active" and ref.retention_class == "dated_licensed"
    with sqlite3.connect(env.state / "tessera.sqlite3") as connection:
        stored = connection.execute(
            "SELECT licence_policy_digest FROM storage_object_refs WHERE ref_id=?", (ref.ref_id,)
        ).fetchone()[0]
    assert stored == row["policy_digest"]
    with pytest.raises(LicensedAdmissionRefused, match="cloud_copies_exceeded"):
        _licensed(publisher, content, profile_id="r2-private-replica")
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        with pytest.raises(LicensedAdmissionRefused, match="licence_label_missing"):
            admission_gate(env.state)(REQUEST | {"licence_label": None}, connection)
        with pytest.raises(LicensedAdmissionRefused, match="destination_unknown"):
            admission_gate(env.state)(REQUEST | {"profile_id": "nope"}, connection)
        with pytest.raises(LicensedAdmissionRefused, match="licence_label_unexpected"):
            admission_gate(env.state)(
                {"retention_class": "dated_record", "data_class": "public", "licence_label": "x"},
                connection,
            )
        assert admission_gate(env.state)(
            {"retention_class": "dated_record", "data_class": "public", "licence_label": None},
            connection,
        ) == {"licence_policy_digest": None}
    finally:
        connection.close()


# -- MCP tools and the v2 manifest entries -------------------------------------------------------


def test_mcp_has_read_and_propose_tools_and_no_approve_tool(tmp_path):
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
    server = create_server(control, data_actions=frozenset(DATA_TOOL_SCOPES.values()))
    names = {t.name for t in asyncio.run(server.list_tools())}
    policy_tools = {n for n in names if "licence" in n}
    assert policy_tools == {
        "tessera_data_licence_policies",
        "tessera_data_licence_policy",
        "tessera_data_propose_licence_policy",
        "tessera_data_withdraw_licence_policy",
    }
    result = asyncio.run(
        server.call_tool(
            "tessera_data_propose_licence_policy",
            {**{k: v for k, v in POLICY.items()}, "idempotency_key": "mcp-p1"},
        )
    )
    body = result[1] if isinstance(result, tuple) else result
    assert body["status"] == "proposed"
    listed = asyncio.run(server.call_tool("tessera_data_licence_policies", {}))
    listed = listed[1] if isinstance(listed, tuple) else listed
    assert listed["policies"][0]["policy_id"] == body["policy_id"]


def test_manifest_entries_match_routes_tools_and_scopes(tmp_path):
    from tessera_mcp.data_tools import DATA_TOOL_SCOPES

    rendered = (ROOT / "docs" / "licence-policy-tools.manifest-v2.json").read_text()
    assert rendered == render_manifest(), "regenerate docs/licence-policy-tools.manifest-v2.json"
    env = Env(tmp_path)
    paths = create_app(env.state).openapi()["paths"]
    fields = json.loads((ROOT / "docs" / "licence-policy-tools.manifest-v2.json").read_text())[
        "tools"
    ][0].keys()
    assert len(fields) == 21
    for entry in manifest_entries():
        assert entry["method"].lower() in paths[entry["path"]]
        assert set(entry["refusal_codes"]) <= known_refusal_codes()
        if entry["permission"] == "owner":
            assert entry["loop_callable"] is False and entry["mcp_tool"] is None
            assert entry["path"].endswith(("/approve", "/reject", "/revoke"))
        else:
            assert DATA_TOOL_SCOPES[entry["mcp_tool"]] == entry["mcp_scope"]
            assert (
                entry["mcp_scope"]
                == {"read": "data:read", "propose": "data:propose"}[entry["permission"]]
            )
