"""Who may change a connector, which browser may finish a sign-in, when lapsed records are expired,
and that the labels of a run stay with their tenant."""

from __future__ import annotations

import hashlib
import re
import sqlite3
import time

import httpx
import pytest
from test_mcp_connector_store import LONG_AGO, World, refused
from test_mcp_connectors_api import (  # noqa: F401 - fixtures
    CODE,
    CUSTOM,
    ORIGIN,
    _ask,
    _the_page,
    api,
    built,
    built_chat,
    built_personal,
    chat,
    place,
    slack,
)
from test_web_server import CSRF, TOKEN, browser, sign_in

from tessera_control.mcp_connector_store import McpRefused
from tessera_control.mcp_sign_in_cookie import cookie_name

# -- who may change a connector -----------------------------------------------------------------


def _restricted(api, ident):  # noqa: F811
    record = api.show(ident)
    snapshot = api.ok("GET", f"/mcp-connectors/{ident}/snapshots")["snapshots"][0]
    base = f"/mcp-connectors/{ident}"
    review = {"decision": "approve", "reason": "r",
              "expected_catalog_sha256": snapshot["upstream_catalog_sha256"]}  # fmt: skip
    tool = record["tools"][0]["upstream_name"]
    tighter = (tool, "destructive_or_financial", "default")
    return {
        "register": ("POST", "/mcp-connectors", {**CUSTOM, "slug": "other"}),
        "catalog": ("POST", "/mcp-connectors", {"kind": "catalog", "catalog_key": "slack"}),
        "admit": ("POST", f"{base}/admit", api.admission(record)),
        "review": ("POST", f"{base}/snapshots/{snapshot['snapshot_id']}/review", review),
        "loosen": ("PUT", *api.policy(ident, (tool, "read_only", "relaxed"))),
        "tighten": ("PUT", *api.policy(ident, tighter, confirm=False)),
        "revoke": ("POST", f"{base}/revoke",
                   {"expected_revision": record["revision"], "reason": "r"}),
    }  # fmt: skip


@pytest.mark.parametrize("who", ["alice", "bob"])
def test_only_the_owner_changes_a_connector(slack, who):  # noqa: F811
    ident = slack.world.slack
    before, asked = slack.show(ident), len(slack.provider.asked)
    for method, path, body in _restricted(slack, ident).values():
        slack.refused(409, "owner_only", method, path, body, who)
    assert slack.show(ident) == before
    assert len(slack.provider.asked) == asked  # no secret was revoked upstream first
    assert {item["state"] for item in slack.links().values()} == {"active"}


def test_the_owner_may_do_each_and_a_repeat_checks_who_asks(api):  # noqa: F811
    made = api.ok("POST", "/mcp-connectors", CUSTOM, status=201)
    ident = made["connector_id"]
    path, body = f"/mcp-connectors/{ident}/admit", api.admission(made)
    api.refused(409, "owner_only", "POST", path, body, "alice", "same")
    done = api.ok("POST", path, body, key="same")
    assert api.ok("POST", path, body, key="same") == done
    api.refused(409, "owner_only", "POST", path, body, "alice", "same")
    assert api.ok("POST", f"/mcp-connectors/{ident}/test", {})["ok"] is True
    api.review(ident)
    api.ok("PUT", *api.policy(ident, ("read", "read_only", "default")))
    end = {"expected_revision": api.show(ident)["revision"], "reason": "r"}
    assert api.ok("POST", f"/mcp-connectors/{ident}/revoke", end)["state"] == "revoked"


def test_an_answer_recorded_for_someone_no_longer_the_owner_is_not_repeated(tmp_path, monkeypatch):
    world = World(tmp_path)
    made = world.connector(admit=False)
    body = {"expected_row_version": made["row_version"],
            "admission_digest": made["current_admission_digest"]}  # fmt: skip
    admit = lambda: world.store.admit_connector(  # noqa: E731
        world.owner, made["connector_id"], "k", body
    )
    assert admit() == admit()
    monkeypatch.setattr(world.store, "_is_root_owner", lambda actor: False)
    refused("owner_only", admit)


def test_a_person_still_manages_their_own_connection(slack):  # noqa: F811
    path = f"/mcp-connections/{slack.world.hers}/revoke"
    slack.refused(404, "not_found", "POST", path, {"reason": "r"}, "bob")
    assert slack.ok("POST", path, {"reason": "r"}, "alice")["state"] == "revoked"
    assert slack.links()[slack.world.bot]["state"] == "active"


# -- which browser may finish a sign-in ---------------------------------------------------------


def _begin(slack):  # noqa: F811
    path = f"/mcp-connectors/{slack.world.slack}/oauth/start"
    reply = slack.send("POST", path, {"principal_kind": "user_delegated"}, "bob")
    assert reply.status_code == 201
    state = re.search(r"[?&]state=([^&]+)", reply.json()["authorization_url"])[1]
    return reply, state, reply.cookies[cookie_name(state)]


def test_the_cookie_is_for_the_callback_only_and_its_value_is_not_kept(slack):  # noqa: F811
    reply, state, nonce = _begin(slack)
    (header,) = reply.headers.get_list("set-cookie")
    attributes = {part.strip().lower() for part in header.split(";")[1:]}
    assert attributes == {
        "httponly", "max-age=600", "path=/mcp-oauth/callback", "samesite=lax", "secure",
    }  # fmt: skip
    assert nonce not in reply.text
    for file in slack.world.env.state.glob("tessera.sqlite3*"):
        assert nonce.encode() not in file.read_bytes()
    row = slack.world.env.query("SELECT state_sha256 FROM mcp_oauth_flows ORDER BY rowid DESC")[0]
    assert row["state_sha256"] != hashlib.sha256(state.encode()).hexdigest()


@pytest.mark.parametrize("held", [None, "", "w" * 43, "other sign-in"])
def test_another_browser_uses_nothing_up(slack, held):  # noqa: F811
    reply, state, nonce = _begin(slack)
    if held == "other sign-in":
        held = _begin(slack)[2]
    slack.client.cookies.clear()
    headers = {} if held is None else {"Cookie": f"{cookie_name(state)}={held}"}
    address = f"/mcp-oauth/callback?state={state}&code={CODE}"
    exchanges = slack.provider.operations().count("oauth_exchange")
    refused_page = _the_page(slack.client.get(address, headers=headers))
    _the_page(slack.client.get(f"/mcp-oauth/callback?state={state}&error=no", headers=headers))
    assert slack.provider.operations().count("oauth_exchange") == exchanges
    flow = reply.json()["flow_id"]
    query = "SELECT status, consumed_at FROM mcp_oauth_flows WHERE flow_id=?"
    assert tuple(slack.world.env.query(query, flow)[0]) == ("pending", None)

    good = {"Cookie": f"{cookie_name(state)}={nonce}"}
    assert _the_page(slack.client.get(address, headers=good)) == refused_page
    assert slack.world.env.query(query, flow)[0]["status"] == "exchanged"


def test_two_sign_ins_of_one_browser_both_finish(slack):  # noqa: F811
    flows = [_begin(slack) for _ in range(2)]
    for reply, state, _ in flows:
        slack.callback(state)
        link = slack.links("bob")[reply.json()["connection_id"]]
        assert link["pending_flow"]["flow_id"] == reply.json()["flow_id"]


def test_the_web_interface_carries_the_cookie_both_ways():
    state, nonce, sent = "s" * 43, "n" * 43, []
    name, start = cookie_name(state), "/mcp-connectors/c1/oauth/start"

    def upstream(request):
        sent.append(request)
        if request.url.path == "/me":
            return httpx.Response(200, json={"principal_id": "p", "org_id": "o"})
        cookies = [("set-cookie", "leak=1"), ("set-cookie", f"{name}={nonce}; Path=/; HttpOnly")]
        return httpx.Response(201, json={"ok": True}, headers=cookies)

    client = browser(upstream, base=ORIGIN, public_origin=ORIGIN)
    assert sign_in(client, TOKEN, ORIGIN).status_code == 200
    headers = {CSRF: client.get("/web/auth/session").json()["csrf"], "Origin": ORIGIN,
               "Idempotency-Key": "k"}  # fmt: skip
    body = {"principal_kind": "user_delegated"}
    reply = client.post(f"/web/api{start}", json=body, headers=headers)
    (header,) = reply.headers.get_list("set-cookie")
    assert header.startswith(f"{name}={nonce};") and "leak" not in header
    for attribute in ("HttpOnly", "Path=/mcp-oauth/callback", "SameSite=lax", "Secure"):
        assert attribute in header
    # No other route relays a cookie.
    other = client.post("/web/api/mcp-connectors/c1/test", json={}, headers=headers)
    assert other.status_code == 201 and "set-cookie" not in other.headers

    page = client.get(f"/mcp-oauth/callback?state={state}&code=c")
    assert sent[-1].headers["cookie"] == f"{name}={nonce}"  # and not the session's cookie
    client.cookies.clear()
    without = client.get(f"/mcp-oauth/callback?state={state}&code=c")
    assert "cookie" not in sent[-1].headers
    assert (without.status_code, without.text) == (page.status_code, page.text)
    assert "set-cookie" not in page.headers and "set-cookie" not in without.headers


# -- expiry -------------------------------------------------------------------------------------


def test_listing_records_what_lapsed(slack):  # noqa: F811
    world = slack.world
    flow = _begin(slack)[0].json()["flow_id"]
    asked = _ask(slack, world.hers)
    world.age("mcp_oauth_flows", "flow_id", flow, LONG_AGO)
    world.age("mcp_call_approvals", "approval_id", asked, LONG_AGO)

    def statuses():
        return (
            world.env.query("SELECT status FROM mcp_oauth_flows WHERE flow_id=?", flow)[0][0],
            world.env.query(
                "SELECT status FROM mcp_call_approvals WHERE approval_id=?", asked
            )[0][0],
        )  # fmt: skip

    assert statuses() == ("pending", "pending")
    path = f"{slack.project}/agent-tool-approvals?status=expired"
    assert [a["approval_id"] for a in slack.ok("GET", path)["approvals"]] == [asked]
    assert statuses() == ("expired", "expired")
    assert [a["approval_id"] for a in slack.ok("GET", path)["approvals"]] == [asked]


def test_listing_writes_only_when_needed_and_outlives_a_failure(slack, monkeypatch, caplog):  # noqa: F811
    hub, calls = slack.app.state.mcp_connectors, []

    def locked():
        calls.append(1)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(hub, "expire_lapsed", locked)
    slack.links()
    assert calls == []
    flow = _begin(slack)[0].json()["flow_id"]
    slack.world.age("mcp_oauth_flows", "flow_id", flow, LONG_AGO)
    assert slack.links() and calls == [1]
    assert "lapsed MCP records were not updated: OperationalError" in caplog.text


def test_listing_does_not_wait_for_a_held_write_lock(slack, caplog):  # noqa: F811
    world = slack.world
    flow = _begin(slack)[0].json()["flow_id"]
    asked = _ask(slack, world.hers)
    world.age("mcp_oauth_flows", "flow_id", flow, LONG_AGO)
    world.age("mcp_call_approvals", "approval_id", asked, LONG_AGO)
    path = f"{slack.project}/agent-tool-approvals?status=expired"

    def statuses():
        return world.env.query(
            "SELECT (SELECT status FROM mcp_oauth_flows WHERE flow_id=?), "
            "(SELECT status FROM mcp_call_approvals WHERE approval_id=?)", flow, asked,
        )[0]  # fmt: skip

    writer = sqlite3.connect(slack.app.state.mcp_connectors.database_path, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        links = slack.links()
        approvals = slack.ok("GET", path)["approvals"]
        waited = time.monotonic() - started
        writer.execute("ROLLBACK")
    finally:
        writer.close()
    assert links and [a["approval_id"] for a in approvals] == [asked]
    assert waited < 5
    assert caplog.text.count("lapsed MCP records were not updated: OperationalError") == 2
    assert tuple(statuses()) == ("pending", "pending")
    assert slack.links()
    assert tuple(statuses()) == ("expired", "expired")


# -- taint --------------------------------------------------------------------------------------


@pytest.fixture
def world(tmp_path):
    world = World(tmp_path)
    world.chat = world.connector()
    world.tools(world.chat)
    world.bot = world.link(world.chat)
    world.granted = world.grant(world.bot)
    return world


def _foreign(world, org, project, label):
    world.env.execute(
        "INSERT INTO mcp_run_taint (org_id, project_id, run_root_id, label, set_at, created_at) "
        "VALUES (?, ?, 'run-1', ?, 't', 't')", org, project, label,
    )  # fmt: skip


@pytest.mark.parametrize("same_org", [True, False])
def test_another_tenants_labels_are_neither_read_nor_taken_over(world, same_org):
    org = world.owner["org_id"] if same_org else "org_other"
    _foreign(world, org, "project_other", "ext_untrusted")
    assert world.store.run_taint(world.owner, world.project, "run-1") == frozenset()
    # Refused before it is sent: its result could not be labelled.
    refused("mcp_state_conflict", world.intent, world.call(world.granted))
    assert world.rows("mcp_call_ledger") == []
    with pytest.raises(McpRefused):
        world.store.add_run_taint(
            world.agent, world.project, "run-1", world.key(), ["ext_untrusted"]
        )
    (row,) = world.rows("mcp_run_taint")
    assert (row["org_id"], row["project_id"]) == (org, "project_other")


def test_a_collision_while_a_call_runs_is_refused_and_not_dropped(world):
    done = world.intent(world.call(world.granted))["call"]["call_id"]
    _foreign(world, "org_other", "p", "ext_untrusted")
    refused("mcp_state_conflict", world.complete, done, result="text")
    assert world.rows("mcp_call_ledger")[0]["outcome"] == "intent"  # not shown as succeeded


def test_a_run_of_the_same_project_keeps_its_labels(world):
    call = world.call(world.granted)
    first = world.intent(call)["call"]["call_id"]
    world.complete(first, result="text")
    held = world.store.run_taint(world.owner, world.project, "run-1")
    second = world.intent(call, "call-2")["call"]
    assert set(second["taint_labels"]) == held and "ext_untrusted" in held
    world.complete(second["call_id"], result="text")
    assert world.store.run_taint(world.owner, world.project, "run-1") == held
