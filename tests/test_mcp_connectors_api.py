"""The MCP connector hub's HTTP routes, from registering to the audit of a call: shapes, who may do
what, refusals and the sign-in callback.

The control API is real and the broker is the real ``BrokerService`` with a scripted server. The
broker has no OAuth operations yet, so ``Provider`` answers those three in its place."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from test_mcp_broker_adapter import Hub, Server
from test_mcp_connector_store import HOST, LONG_AGO, POST, READ, World

from tessera_control import mcp_connectors_api
from tessera_control.api import create_app
from tessera_control.mcp_broker_client import McpBrokerWire
from tessera_control.mcp_connector_hub import redirect_uri
from tessera_control.mcp_connector_store import McpRefused
from tessera_control.mcp_idempotency import ROUTES
from tessera_control.route_access import access_table

ORIGIN = "https://research.example"
ACCESS_TOKEN = "synthetic-access-token-never-shown"
VERIFIER = "synthetic-pkce-verifier-never-shown"
CODE = "synthetic-code-never-shown"
CHALLENGE = "c" * 43
SLACK_POST, SLACK_READ = "mcp_slack_post_message", "mcp_slack_list_channels"
CUSTOM = {
    "kind": "custom", "slug": "chat", "display_name": "Example chat",
    "endpoint_url": f"https://{HOST}/mcp", "auth_mode": "none",
    "egress_destinations": [{"host": HOST, "port": 443}],
}  # fmt: skip


class Provider:
    """The broker's line exchange: OAuth operations are scripted, the rest is the real broker."""

    def __init__(self, hub):
        self.hub, self.asked = hub, []
        self.account, self.revocation, self.fails = "ada@chat", "succeeded", set()

    def __call__(self, line):
        request = json.loads(line)
        operation, params = request["op"], request["params"]
        self.asked.append((operation, params))
        if operation not in ("oauth_begin", "oauth_exchange", "revoke_secret"):
            return self.hub._exchange(line)
        if operation in self.fails:
            error = {"code": "upstream_unavailable", "message": ACCESS_TOKEN, "request_sent": True}
            answer = {"ok": False, "error": error}
        else:
            answer = {"ok": True, "result": getattr(self, operation)(params)}
        return json.dumps({"id": request["id"], **answer}).encode() + b"\n"

    def oauth_begin(self, params):
        return {"client_id": "client-1", "code_challenge": CHALLENGE, "scopes": ["chat:read"],
                "verifier": VERIFIER}  # fmt: skip

    def oauth_exchange(self, params):
        return {"external_account_label": self.account, "external_account_hash": "e" * 64,
                "granted_scopes": ["chat:read"],
                "secret": {"secret_version": params["secret_ref"]["secret_version"],
                           "kek_id": "kek-1", "secret_blob_sha256": "f" * 64}}  # fmt: skip

    def revoke_secret(self, params):
        return {"upstream_revocation": self.revocation}

    def operations(self):
        return [name for name, _ in self.asked]


class Api:
    """The control API over a world, with the credentials of everyone in it. Building the whole
    application takes seconds, so one is kept for each state directory; its state is the test's."""

    built = {}

    def __init__(self, world, tools=("post", "read")):
        self.world, self.server = world, Server(tools)
        self.hub = Hub(world, self.server)
        self.provider = Provider(self.hub)
        wire, state = McpBrokerWire(self.provider), world.env.state
        if state not in self.built:
            self.built[state] = create_app(state, mcp_broker=wire, mcp_oauth_origin=ORIGIN)
        self.app = self.built[state]
        self.app.state.mcp_connectors.broker = wire
        self.app.state.mcp_connectors._redirect_uri = redirect_uri(ORIGIN)
        self.app.state.mcp_callback_limiter.__init__(limit=mcp_connectors_api.CALLBACK_LIMIT)
        self.client = TestClient(self.app, raise_server_exceptions=False)
        header = (world.env.state / "owner.header").read_text().strip()
        self.headers = {"owner": {"Authorization": header.split(": ", 1)[1]}}
        for name in ("alice", "bob", "agent"):
            token = f"synthetic-{name}-token-" + "x" * 30
            self.headers[name] = {"Authorization": f"Bearer {token}"}
        self.project = f"/projects/{world.project}"

    def send(self, method, path, body=None, who="owner", key=None):
        headers = dict(self.headers[who]) if who else {}
        if method != "GET":
            headers["Idempotency-Key"] = key or self.world.key()
        reply = self.client.request(method, path, headers=headers, json=body)
        for secret in (ACCESS_TOKEN, VERIFIER, CODE, "secret_blob_sha256", "kek_id",
                       "state_sha256", "external_account_hash", "org_id"):  # fmt: skip
            assert secret not in reply.text, (method, path, secret)
        return reply

    def ok(self, method, path, body=None, who="owner", status=200, key=None):
        reply = self.send(method, path, body, who, key)
        assert reply.status_code == status, reply.text
        return reply.json()

    def refused(self, status, code, method, path, body=None, who="owner", key=None):
        reply = self.send(method, path, body, who, key)
        assert (reply.status_code, reply.json().get("code")) == (status, code), reply.text
        assert isinstance(reply.json()["detail"], str)
        return reply.json()

    # -- steps
    def show(self, ident):
        return self.ok("GET", f"/mcp-connectors/{ident}")

    def admission(self, made):
        return {"expected_revision": made["revision"], "acknowledge_data_flow": True,
                "expected_admission_digest": made["admission_digest"]}  # fmt: skip

    def add(self, body, admit=True):
        made = self.ok("POST", "/mcp-connectors", body, status=201)
        if admit:
            path = f"/mcp-connectors/{made['connector_id']}/admit"
            made = self.ok("POST", path, self.admission(made))
        return made

    def review(self, ident, decision="approve"):
        (snapshot, *_) = self.ok("GET", f"/mcp-connectors/{ident}/snapshots")["snapshots"]
        body = {"decision": decision, "reason": "read it",
                "expected_catalog_sha256": snapshot["upstream_catalog_sha256"]}  # fmt: skip
        path = f"/mcp-connectors/{ident}/snapshots/{snapshot['snapshot_id']}/review"
        return self.ok("POST", path, body)

    def policy(self, ident, *tools, confirm=True, revision=None):
        body = {"expected_revision": revision or self.show(ident)["revision"], "tools": [
            {"upstream_name": n, "effect_class": e, "approval_rule": r} for n, e, r in tools
        ]}  # fmt: skip
        return f"/mcp-connectors/{ident}/tool-policy", {
            **body, **({"confirm_loosening": True} if confirm else {}),
        }  # fmt: skip

    def callback(self, state, code=CODE, **more):
        return self.client.get("/mcp-oauth/callback", params={"state": state, "code": code, **more})

    def start(self, ident, who="owner", kind="service_account", **more):
        path = f"/mcp-connectors/{ident}/oauth/start"
        flow = self.ok("POST", path, {"principal_kind": kind, **more}, who, 201)
        query = parse_qs(urlsplit(flow["authorization_url"]).query)
        return flow, query["state"][0]

    def connect(self, ident, who="owner", kind="service_account"):
        flow, state = self.start(ident, who, kind)
        assert self.callback(state).status_code == 200
        body = {"expected_account_label": self.provider.account}
        return self.ok("POST", f"/mcp-oauth-flows/{flow['flow_id']}/confirm", body, who)

    def links(self, who="owner", query=""):
        found = self.ok("GET", f"/mcp-connections{query}", who=who)["connections"]
        return {item["connection_id"]: item for item in found}

    def grant_body(self, link, *names, **changes):
        return {"agent_principal_id": self.world.agent["id"], "tool_names": list(names),
                "connection_id": link, "max_effect_class": "write_external",
                "allow_unattended": False, "max_calls_per_day": 5,
                "expires_at": (datetime.now(UTC) + timedelta(days=7)).isoformat(),
                **changes}  # fmt: skip


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    world = World(tmp_path_factory.mktemp("world"))
    world.agent = world.env.agent(["mcp_tools", "loop:pause"], "agent2")
    world.env.agent(["mcp_tools"], "agent3")
    return world


@pytest.fixture(scope="module")
def built_chat(built, tmp_path_factory):
    """A custom connector with two tools, a service connection and the agent's grant."""
    world = built.copy(tmp_path_factory.mktemp("chat") / "state")
    world.chat = world.connector()
    world.tools(world.chat)
    world.bot = world.link(world.chat)
    world.granted = world.grant(world.bot)
    return world


@pytest.fixture(scope="module")
def built_personal(built, tmp_path_factory):
    """Slack, signed in to by the owner for a bot and by Alice for herself; both granted."""
    world = built.copy(tmp_path_factory.mktemp("personal") / "state")
    world.env.execute(
        "INSERT INTO enrolled_people (principal_id, org_id, label, enrolled_by_principal_id, "
        "enrolled_at) VALUES (?, ?, 'Alice', ?, '2026-01-01T00:00:00Z')",
        world.alice["id"], world.owner["org_id"], world.owner["id"],
    )  # fmt: skip
    api = Api(world, ("post_message", "list_channels"))
    ident = api.add({"kind": "catalog", "catalog_key": "slack"})["connector_id"]
    world.slack = ident
    world.bot = api.connect(ident)["connection_id"]
    world.hers = api.connect(ident, "alice", "user_delegated")["connection_id"]
    assert api.ok("POST", f"/mcp-connectors/{ident}/test", {})["ok"] is True
    api.review(ident)
    rules = [
        ("post_message", "write_external", "default"),
        ("list_channels", "read_only", "default"),
    ]
    api.ok("PUT", *api.policy(ident, *rules))
    path, names = f"{api.project}/mcp-grants", (SLACK_POST, SLACK_READ)
    world.bot_grant = api.ok("POST", path, api.grant_body(world.bot, *names), status=201)
    world.her_grant = api.ok("POST", path, api.grant_body(world.hers, *names), "alice", 201)
    return world


@pytest.fixture(scope="module")
def place(tmp_path_factory):
    """A copy of a world, always in the one directory that the module's application reads."""
    state = tmp_path_factory.mktemp("served") / "state"

    def put(world):
        shutil.rmtree(state, ignore_errors=True)
        return world.copy(state)

    yield put
    Api.built.pop(state, None)


@pytest.fixture
def api(built, place):
    return Api(place(built))


@pytest.fixture
def chat(built_chat, place):
    return Api(place(built_chat))


@pytest.fixture
def slack(built_personal, place):
    return Api(place(built_personal), ("post_message", "list_channels"))


# -- the contract -----------------------------------------------------------------------------


def _plain(path):
    return re.sub(r"\{[^}]*\}", "{}", path)


def test_exactly_the_contract_is_served(api):
    served = {
        (method, _plain(path)): permission
        for (method, path), permission in access_table(api.app).items()
        if "/mcp-" in path or "/agent-tool-approvals" in path
    }
    assert set(served) == {(route.method, _plain(route.path)) for route in ROUTES}
    assert len(ROUTES) == 20
    assert served.pop(("GET", "/mcp-oauth/callback")) == "public"
    assert set(served.values()) == {"owner"}


@pytest.mark.parametrize("who", ["agent", None])
def test_no_agent_and_nobody_unauthenticated_reaches_a_signed_in_route(chat, who):
    before = chat.world.env.query("SELECT COUNT(*) FROM operator_audit_events")[0][0]
    for route in ROUTES:
        if route.access == "unauthenticated_state_bound":
            continue
        path = route.path.replace("{id}", chat.world.project)
        path = path.replace("{connector}", chat.world.chat["connector_id"])
        path = path.replace("{connection}", chat.world.bot["connection_id"])
        path = path.replace("{grant}", chat.world.granted["grant_id"])
        path = re.sub(r"\{[^}]*\}", "x", path)
        status, code = (403, "owner_route_denied") if who else (401, "unauthorized")
        chat.refused(status, code, route.method, path, None if route.method == "GET" else {}, who)
    assert chat.world.env.query("SELECT COUNT(*) FROM operator_audit_events")[0][0] == before
    assert chat.provider.asked == []


# -- connectors -------------------------------------------------------------------------------


def test_a_custom_connector_from_draft_to_a_policy(api):
    made = api.ok("POST", "/mcp-connectors", CUSTOM, status=201)
    ident = made["connector_id"]
    assert (made["state"], made["revision"], made["kind"]) == ("draft", 1, "custom")
    assert made["egress_destinations"] == [{"host": HOST, "port": 443}]
    assert re.fullmatch("[0-9a-f]{64}", made["admission_digest"])
    assert made["oauth_authorization_endpoint"] is None and made["last_handshake"] is None
    assert made["tools"] == []

    # A person tests before admitting, and the connector stays a draft.
    result = api.ok("POST", f"/mcp-connectors/{ident}/test", {})
    assert (result["ok"], result["error"], result["state"]) == (True, None, "draft")
    assert result["server_info"] == {"name": "chat", "version": "1"}
    assert result["protocol_version"] == "2025-06-18"
    assert result["tools"] == [{"name": n, "description": "Does it."} for n in ("post", "read")]
    assert api.server.calls == []
    tested = api.show(ident)
    assert tested["last_handshake"]["ok"] is True and tested["last_handshake"]["error"] is None
    assert [t["enabled"] for t in tested["tools"]] == [False, False]

    admitted = api.ok("POST", f"/mcp-connectors/{ident}/admit", api.admission(tested))
    assert (admitted["state"], admitted["revision"]) == ("active", 2)
    assert admitted["admission_digest"] == made["admission_digest"]
    assert [item["connector_id"] for item in api.ok("GET", "/mcp-connectors")["connectors"]] == [
        ident
    ]

    reviewed = api.review(ident)
    assert (reviewed["status"], reviewed["reviewed_by"]) == ("approved", api.world.owner["id"])
    (snapshot,) = api.ok("GET", f"/mcp-connectors/{ident}/snapshots")["snapshots"]
    assert snapshot["server_info"] == {"name": "chat", "version": "1"}
    assert [tool["name"] for tool in snapshot["tools"]] == ["post", "read"]
    assert snapshot["tools"][0]["input_schema"]["type"] == "object"

    before = api.show(ident)["revision"]
    rules = ("read", "read_only", "default"), ("post", "destructive_or_financial", "default")
    done = api.ok("PUT", *api.policy(ident, *rules))
    assert done["revision"] == before + 1
    tools = {tool["upstream_name"]: tool for tool in api.show(ident)["tools"]}
    assert tools["read"] == {
        "upstream_name": "read", "exposed_name": READ, "description": "Does it.", "status": "ok",
        "effect_class": "read_only", "approval_rule": "default", "idempotency_mode": "none",
        "data_class_out": "private", "cost_class": "metered_provider", "policy_set": True,
        "enabled": True, "quarantined": False,
    }  # fmt: skip


def test_a_catalog_connector_takes_its_terms_from_the_catalog(api):
    made = api.add({"kind": "catalog", "catalog_key": "slack"}, admit=False)
    assert (made["slug"], made["auth_mode"]) == ("slack", "oauth_pkce")
    assert made["oauth_authorization_endpoint"] == "https://auth.slack.example/authorize"
    again = {"kind": "catalog", "catalog_key": "slack"}
    api.refused(409, "mcp_name_taken", "POST", "/mcp-connectors", again)
    api.refused(400, "invalid_request", "POST", "/mcp-connectors", {**again, "catalog_key": "no"})


@pytest.mark.parametrize(
    "change",
    [
        {"token": "synthetic"},
        {"auth_mode": "oauth_pkce"},
        {"egress_destinations": []},
        {"egress_destinations": [{"host": HOST, "port": 8443}]},
        {"egress_destinations": [{"host": HOST, "port": 443, "path": "/"}]},
        {"kind": "catalog"},
        {"kind": "other"},
        {"slug": None},
    ],
)
def test_a_registration_body_is_closed(api, change):
    api.refused(422, "invalid_request", "POST", "/mcp-connectors", {**CUSTOM, **change})
    assert api.ok("GET", "/mcp-connectors") == {"connectors": []}


@pytest.mark.parametrize(
    "url", ["http://mcp.chat.example/", "https://127.0.0.1/", "https://other.example/mcp"]
)
def test_an_endpoint_outside_the_rules_is_refused(api, url):
    body = {**CUSTOM, "endpoint_url": url}
    api.refused(400, "invalid_request", "POST", "/mcp-connectors", body)


def test_every_body_refuses_an_unknown_field(chat):
    ident, link = chat.world.chat["connector_id"], chat.world.bot["connection_id"]
    connector = f"/mcp-connectors/{ident}"
    digest = "a" * 64
    bodies = {
        f"{connector}/admit": chat.admission(chat.show(ident)),
        f"{connector}/revoke": {"expected_revision": 1, "reason": "r"},
        f"{connector}/test": {},
        f"{connector}/snapshots/x/review": {
            "decision": "approve", "expected_catalog_sha256": digest, "reason": "r"},
        f"{connector}/oauth/start": {"principal_kind": "service_account"},
        f"/mcp-connections/{link}/revoke": {"reason": "r"},
        "/mcp-oauth-flows/x/confirm": {"expected_account_label": "a"},
        f"{chat.project}/mcp-grants": chat.grant_body(link, READ),
        f"{chat.project}/mcp-grants/x/revoke": {"reason": "r"},
        f"{chat.project}/agent-tool-approvals/x/decide": {
            "decision": "deny", "expected_args_sha256": digest},
    }  # fmt: skip
    for path, body in bodies.items():
        extra = {**body, "org_id_claimed": "x"}
        chat.refused(422, "invalid_request", "POST", path, extra)
    path, body = chat.policy(ident, ("read", "read_only", "default"))
    chat.refused(422, "invalid_request", "PUT", path, {**body, "extra": 1})
    assert "revoked" not in {item["state"] for item in chat.links().values()}


def test_an_admission_names_the_record_that_was_read(api):
    made = api.add(CUSTOM, admit=False)
    path, body = f"/mcp-connectors/{made['connector_id']}/admit", api.admission(made)
    api.refused(409, "mcp_revision_conflict", "POST", path, {**body, "expected_revision": 2})
    wrong = {**body, "expected_admission_digest": "0" * 64}
    api.refused(409, "mcp_digest_mismatch", "POST", path, wrong)
    api.refused(422, "invalid_request", "POST", path, {**body, "acknowledge_data_flow": False})
    api.refused(404, "not_found", "POST", "/mcp-connectors/missing/admit", body)
    assert api.ok("POST", path, body, key="k")["state"] == "active"
    assert api.ok("POST", path, body, key="k")["revision"] == 2  # repeated, not done again
    api.refused(409, "conflict", "POST", path, wrong, key="k")
    reply = api.client.post(path, headers=api.headers["owner"], json=body)
    assert (reply.status_code, reply.json()["code"]) == (400, "invalid_request")  # no key


def test_a_policy_batch_is_all_or_nothing(chat):
    ident = chat.world.chat["connector_id"]
    path, body = chat.policy(ident, ("read", "write_external", "default"),
                             ("post", "read_only", "default"), confirm=False)  # fmt: skip
    chat.refused(409, "tool_policy_loosening", "PUT", path, body)
    tools = {tool["upstream_name"]: tool["effect_class"] for tool in chat.show(ident)["tools"]}
    assert tools == {"post": "write_external", "read": "read_only"}
    chat.ok("PUT", path, {**body, "confirm_loosening": True})
    # The revision moved, so what was read before no longer counts.
    chat.refused(409, "mcp_revision_conflict", "PUT", path, {**body, "confirm_loosening": True})
    twice = chat.policy(ident, *[("read", "write_external", "default")] * 2)
    chat.refused(400, "invalid_request", "PUT", *twice)
    unknown = chat.policy(ident, ("gone", "read_only", "default"))
    chat.refused(404, "not_found", "PUT", *unknown)


def test_a_relaxed_rule_is_recorded_and_a_stricter_one_is_refused(chat):
    ident = chat.world.chat["connector_id"]
    chat.ok("PUT", *chat.policy(ident, ("post", "write_external", "relaxed")))
    rules = {tool["upstream_name"]: tool["approval_rule"] for tool in chat.show(ident)["tools"]}
    assert rules == {"post": "relaxed", "read": "default"}
    always = chat.policy(ident, ("post", "write_external", "always"))
    chat.refused(409, "approval_rule_unsupported", "PUT", *always)


# -- testing a server -------------------------------------------------------------------------


def test_a_test_finds_drift_and_repeats_from_the_record(chat):
    ident = chat.world.chat["connector_id"]
    path = f"/mcp-connectors/{ident}/test"
    chat.server.description = "Does something else."
    found = chat.ok("POST", path, {}, key="t-1")
    assert (found["ok"], found["state"], found["snapshot_status"]) == (
        True, "quarantined", "pending_review",
    )  # fmt: skip
    assert found["drift"]["quarantined_tools"] == ["post", "read"]
    contacted = len(chat.server.requests)
    assert chat.ok("POST", path, {}, key="t-1") == found
    assert len(chat.server.requests) == contacted
    other = {"connection_id": chat.world.bot["connection_id"]}
    chat.refused(409, "idempotency_key_reused", "POST", path, other, key="t-1")

    shown = chat.show(ident)
    assert all(tool["quarantined"] for tool in shown["tools"])
    assert {tool["description"] for tool in shown["tools"]} == {"Does it."}  # what was approved
    listed = chat.ok("GET", f"/mcp-connectors/{ident}/snapshots")["snapshots"]
    assert [item["status"] for item in listed] == ["pending_review", "approved"]
    assert all("tools" in item for item in listed)
    stale = chat.policy(ident, ("read", "write_external", "default"))
    chat.review(ident)
    assert chat.show(ident)["state"] == "active"
    chat.refused(409, "mcp_revision_conflict", "PUT", *stale)


def test_a_rejected_snapshot_stays_quarantined(chat):
    ident = chat.world.chat["connector_id"]
    chat.server.names.append("extra")
    chat.server.description = "New."
    snapshot = chat.ok("POST", f"/mcp-connectors/{ident}/test", {})["snapshot_id"]
    path = f"/mcp-connectors/{ident}/snapshots/{snapshot}/review"
    body = {"decision": "approve", "expected_catalog_sha256": "0" * 64, "reason": "r"}
    chat.refused(409, "mcp_digest_mismatch", "POST", path, body)
    assert chat.review(ident, "reject")["status"] == "rejected"
    assert chat.show(ident)["state"] == "quarantined"


def test_a_test_that_fails_says_so_with_a_code(chat):
    ident = chat.world.chat["connector_id"]
    chat.server.down = True
    found = chat.ok("POST", f"/mcp-connectors/{ident}/test", {})
    assert (found["ok"], found["state"], found["tools"]) == (False, "degraded", None)
    assert re.fullmatch("[a-z_]+", found["error"])
    assert chat.show(ident)["last_handshake"]["error"] == found["error"]


def test_without_a_broker_nothing_is_claimed(api):
    ident = api.add(CUSTOM)["connector_id"]
    client = TestClient(create_app(api.world.env.state))
    headers = {**api.headers["owner"], "Idempotency-Key": "none"}
    found = client.post(f"/mcp-connectors/{ident}/test", headers=headers, json={}).json()
    assert (found["ok"], found["error"], found["state"]) == (False, "broker_unavailable", "active")
    assert api.show(ident)["last_handshake"] is None


# -- signing in -------------------------------------------------------------------------------


def test_a_sign_in_is_confirmed_by_the_person_who_started_it(slack):
    ident = slack.world.slack
    slack.provider.account = "bob@chat"
    flow, state = slack.start(ident, "bob", "user_delegated")
    url = urlsplit(flow["authorization_url"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == "https://auth.slack.example/authorize"
    query = {name: value for name, (value,) in parse_qs(url.query).items()}
    assert query == {
        "response_type": "code", "client_id": "client-1", "state": state, "scope": "chat:read",
        "redirect_uri": f"{ORIGIN}/mcp-oauth/callback", "code_challenge": CHALLENGE,
        "code_challenge_method": "S256", "resource": "https://mcp.slack.example/mcp",
    }  # fmt: skip
    assert set(flow) == {
        "flow_id", "connection_id", "connector_id", "expires_at", "authorization_url",
    }  # fmt: skip
    link = flow["connection_id"]
    assert slack.links("bob")[link]["pending_flow"] is None  # nothing to confirm yet

    slack.callback(state)
    waiting = slack.links("bob")[link]
    assert (waiting["state"], waiting["principal_kind"]) == ("pending", "user_delegated")
    assert waiting["pending_flow"] == {
        "flow_id": flow["flow_id"], "external_account_label": "bob@chat",
        "initiating_principal_id": slack.world.bob["id"],
    }  # fmt: skip
    assert slack.links("owner")[link]["pending_flow"] is None

    path = f"/mcp-oauth-flows/{flow['flow_id']}/confirm"
    body = {"expected_account_label": "bob@chat"}
    for other in ("alice", "owner"):
        slack.refused(404, "not_found", "POST", path, body, other)
    wrong = {"expected_account_label": "someone@chat"}
    slack.refused(409, "external_account_mismatch", "POST", path, wrong, "bob")
    done = slack.ok("POST", path, body, "bob")
    assert (done["state"], done["external_account_label"]) == ("active", "bob@chat")
    assert done["granted_scopes"] == ["chat:read"]
    slack.refused(409, "oauth_flow_invalid", "POST", path, body, "bob")


def _the_page(reply, status=200):
    assert reply.status_code == status
    assert reply.text == mcp_connectors_api.CALLBACK_PAGE
    assert reply.headers["cache-control"] == "no-store"
    assert reply.headers["content-type"].startswith("text/html")
    return dict(reply.headers)


def test_the_callback_answers_the_same_whatever_happened(slack):
    ident = slack.world.slack
    _, state = slack.start(ident)
    good = _the_page(slack.callback(state))
    asked = slack.provider.operations().count("oauth_exchange")
    assert asked == 1
    assert _the_page(slack.callback(state)) == good  # used
    assert _the_page(slack.callback("unknown-" + "x" * 40)) == good
    for query in ("", "state=a&state=b&code=c", "code=c", "state=%ff&code=c", "x" * 9000):
        assert _the_page(slack.client.get(f"/mcp-oauth/callback?{query}")) == good
    assert slack.provider.operations().count("oauth_exchange") == asked


def test_a_state_works_for_ten_minutes(slack):
    flow, state = slack.start(slack.world.slack)
    row = slack.world.env.query("SELECT * FROM mcp_oauth_flows WHERE flow_id=?", flow["flow_id"])[0]
    begun, ends = (datetime.fromisoformat(row[name]) for name in ("created_at", "expires_at"))
    assert ends - begun == timedelta(minutes=10)
    slack.world.age("mcp_oauth_flows", "flow_id", flow["flow_id"], LONG_AGO)
    _the_page(slack.callback(state))
    assert "oauth_exchange" not in slack.provider.operations()


def test_the_callback_is_rate_limited(api):
    limit = mcp_connectors_api.CALLBACK_LIMIT
    for _ in range(limit):
        _the_page(api.callback("unknown-" + "x" * 40))
    headers = _the_page(api.callback("unknown-" + "x" * 40), 429)
    assert headers["retry-after"] == "60"


@pytest.mark.parametrize("how", ["denied", "exchange"])
def test_a_sign_in_that_fails_leaves_nothing_to_confirm(slack, caplog, how):
    flow, state = slack.start(slack.world.slack)
    with caplog.at_level(logging.DEBUG):
        if how == "denied":
            reply = slack.client.get(f"/mcp-oauth/callback?state={state}&error=access_denied")
        else:
            slack.provider.fails.add("oauth_exchange")
            reply = slack.callback(state)
    _the_page(reply)
    kept = [r.getMessage() for r in caplog.records if r.name.startswith("tessera")]
    assert not any(secret in line for line in kept for secret in (state, CODE, ACCESS_TOKEN))
    assert slack.links()[flow["connection_id"]]["pending_flow"] is None
    row = slack.world.env.query("SELECT * FROM mcp_oauth_flows WHERE flow_id=?", flow["flow_id"])[0]
    assert row["status"] == "failed"


def test_the_access_log_hides_the_reply():
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1", "GET", f"/mcp-oauth/callback?state=s&code={CODE}", "1.1", 200), None,
    )  # fmt: skip
    assert mcp_connectors_api._hide_callback_query(record)
    assert CODE not in record.getMessage() and "[hidden]" in record.getMessage()


def test_who_may_start_which_sign_in(slack):
    ident, world = slack.world.slack, slack.world
    path = f"/mcp-connectors/{ident}/oauth/start"
    service = {"principal_kind": "service_account"}
    slack.refused(409, "owner_only", "POST", path, service, "bob")
    again = {"principal_kind": "user_delegated", "connection_id": world.hers}
    for other in ("bob", "owner"):
        slack.refused(404, "not_found", "POST", path, again, other)
    mixed = {**again, "principal_kind": "service_account"}
    slack.refused(400, "invalid_request", "POST", path, mixed, "alice")
    flow, state = slack.start(ident, "alice", "user_delegated", connection_id=world.hers)
    assert flow["connection_id"] == world.hers
    slack.provider.account = "ada@chat"
    slack.callback(state)
    assert slack.provider.asked[-1][1]["secret_ref"]["secret_version"] == 2


def test_a_sign_in_the_broker_cannot_start_records_nothing(slack):
    path, body = f"/mcp-connectors/{slack.world.slack}/oauth/start", {
        "principal_kind": "service_account"}  # fmt: skip
    before = len(slack.links())
    slack.provider.fails.add("oauth_begin")
    slack.refused(409, "oauth_unavailable", "POST", path, body)
    assert len(slack.links()) == before
    # The broker as it is today does not know the operation, and says so.
    slack.app.state.mcp_connectors.broker = slack.hub.wire
    slack.refused(409, "oauth_unavailable", "POST", path, body)
    slack.app.state.mcp_connectors._redirect_uri = None
    slack.refused(409, "oauth_redirect_unavailable", "POST", path, body)


def test_a_connector_that_does_not_use_oauth_starts_no_sign_in(chat):
    path = f"/mcp-connectors/{chat.world.chat['connector_id']}/oauth/start"
    chat.refused(409, "mcp_state_conflict", "POST", path, {"principal_kind": "service_account"})


@pytest.mark.parametrize(
    "origin", ["http://host.example", "https://u:p@host.example", "https://host.example/a", "x"]
)
def test_the_reply_address_is_https_or_loopback(origin):
    with pytest.raises(ValueError):
        redirect_uri(origin)
    assert redirect_uri("http://127.0.0.1:8765") == "http://127.0.0.1:8765/mcp-oauth/callback"


# -- whose records ----------------------------------------------------------------------------


def test_a_person_sees_only_their_own_connections(slack):
    world = slack.world
    assert set(slack.links()) == {world.bot, world.hers}
    assert set(slack.links("alice")) == {world.hers}
    assert slack.links("bob") == {}
    hers = slack.links("alice")[world.hers]
    assert (hers["owner_principal_id"], hers["owner_display_name"]) == (world.alice["id"], "Alice")
    assert slack.links()[world.bot]["owner_principal_id"] is None
    assert slack.links(query="?connector_id=missing") == {}
    first = slack.ok("GET", "/mcp-connections?offset=0&limit=1")
    second = slack.ok("GET", "/mcp-connections?offset=1&limit=1")
    assert (first["next_offset"], second["next_offset"]) == (1, None)
    assert first["connections"] != second["connections"]
    for query in ("limit=0", "limit=201", "offset=-1"):
        slack.refused(422, "invalid_request", "GET", f"/mcp-connections?{query}")


def test_only_its_person_or_the_owner_revokes_a_connection(slack):
    world, body = slack.world, {"reason": "left"}
    hers, bot = (f"/mcp-connections/{link}/revoke" for link in (world.hers, world.bot))
    slack.refused(404, "not_found", "POST", hers, body, "bob")
    slack.refused(404, "not_found", "POST", bot, body, "alice")
    assert "revoke_secret" not in slack.provider.operations()
    done = slack.ok("POST", hers, body, "alice", key="r")
    assert (done["state"], done["revoked_grants"]) == ("revoked", 1)
    assert done["upstream_revocation"] == "succeeded"
    asked = len(slack.provider.asked)
    assert slack.ok("POST", hers, body, "alice", key="r") == done
    assert len(slack.provider.asked) == asked  # the repeat contacts nobody
    slack.refused(409, "idempotency_key_reused", "POST", hers, {"reason": "x"}, "alice", "r")
    slack.refused(409, "mcp_state_conflict", "POST", hers, body, "alice")
    slack.provider.fails.add("revoke_secret")
    assert slack.ok("POST", bot, body)["upstream_revocation"] == "failed"


def test_a_connection_is_out_of_use_before_the_provider_is_asked(slack):
    seen = []
    real = slack.provider.revoke_secret
    slack.provider.revoke_secret = lambda params: (
        seen.append(slack.links()[slack.world.bot]["state"]) or real(params)
    )
    slack.ok("POST", f"/mcp-connections/{slack.world.bot}/revoke", {"reason": "r"})
    assert seen == ["reauth_required"]


def test_revoking_a_connector_ends_everything_on_it(slack):
    ident = slack.world.slack
    path, revision = f"/mcp-connectors/{ident}/revoke", slack.show(ident)["revision"]
    stale = {"expected_revision": revision + 1, "reason": "r"}
    slack.refused(409, "mcp_revision_conflict", "POST", path, stale)
    assert "revoke_secret" not in slack.provider.operations()
    body = {"expected_revision": revision, "reason": "closing"}
    done = slack.ok("POST", path, body, key="r")
    assert (done["state"], done["revoked_connections"], done["revoked_grants"]) == ("revoked", 2, 2)
    assert done["upstream_revocation"] == "succeeded"
    assert slack.ok("POST", path, body, key="r") == done
    assert {item["state"] for item in slack.links().values()} == {"revoked"}
    grants = slack.ok("GET", f"{slack.project}/mcp-grants?status=active")
    assert grants == {"grants": [], "next_offset": None}


# -- grants -----------------------------------------------------------------------------------


def test_grants_belong_to_the_person_whose_account_they_use(slack):
    world, path = slack.world, f"{slack.project}/mcp-grants"

    def seen(who, query=""):
        found = slack.ok("GET", path + query, who=who)["grants"]
        return {item["grant_id"] for item in found}

    bots, hers = world.bot_grant["grant_id"], world.her_grant["grant_id"]
    assert (seen("owner"), seen("alice"), seen("bob")) == ({bots, hers}, {hers}, set())
    assert seen("owner", f"?connection_id={world.hers}&status=active") == {hers}
    assert world.her_grant["delegating_user_id"] == world.alice["id"]
    assert world.her_grant["tool_names"] == [SLACK_READ, SLACK_POST]

    on_hers, on_bot = (slack.grant_body(link, SLACK_READ) for link in (world.hers, world.bot))
    for other in ("bob", "owner"):
        slack.refused(409, "delegator_mismatch", "POST", path, on_hers, other)
    slack.refused(409, "owner_only", "POST", path, on_bot, "alice")

    body = {"reason": "done"}
    slack.refused(404, "not_found", "POST", f"{path}/{hers}/revoke", body, "bob")
    slack.refused(404, "not_found", "POST", f"{path}/{bots}/revoke", body, "alice")
    ended = slack.ok("POST", f"{path}/{hers}/revoke", body, "alice")
    assert (ended["status"], ended["revoked_by"]) == ("revoked", world.alice["id"])
    slack.refused(409, "grant_revoked", "POST", f"{path}/{hers}/revoke", body)
    assert slack.ok("POST", f"{path}/{bots}/revoke", body)["status"] == "revoked"


def test_a_grant_must_have_sound_terms(slack):
    path, link = f"{slack.project}/mcp-grants", slack.world.bot
    both = slack.grant_body(link, SLACK_READ, tool_class="read_only")
    slack.refused(409, "grant_invalid", "POST", path, both)
    unattended = slack.grant_body(link, SLACK_READ, allow_unattended=True)
    slack.refused(409, "grant_invalid", "POST", path, unattended)
    slack.refused(409, "tool_not_allowed", "POST", path, slack.grant_body(link, "mcp_slack_no"))
    no_time = slack.grant_body(link, SLACK_READ, expires_at="soon")
    slack.refused(400, "invalid_request", "POST", path, no_time)
    nobody = slack.grant_body(link, SLACK_READ, agent_principal_id="principal_none")
    slack.refused(404, "not_found", "POST", path, nobody)
    slack.refused(404, "not_found", "GET", "/projects/elsewhere/mcp-grants")
    by_class = slack.grant_body(link, tool_class="read_only", max_effect_class="read_only")
    del by_class["tool_names"]
    made = slack.ok("POST", path, by_class, status=201)
    assert (made["tool_names"], made["tool_class"]) == (None, "read_only")


# -- approvals and calls ----------------------------------------------------------------------


def _ask(api, link):
    """The agent asks to post through one connection; the approval that waits for a person."""
    if link == api.world.hers:
        api.hub.on_behalf_of(api.world.alice)
        grant = api.world.bot_grant["grant_id"]
    else:
        grant = api.world.her_grant["grant_id"]
    who = api.world.owner if link == api.world.hers else api.world.alice
    api.world.store.revoke_grant(who, api.world.project, grant, api.world.key(), {"reason": "r"})
    args = {"text": "say hello, password=synthetic-hidden-value"}
    return api.hub.refused("approval_required", SLACK_POST, args)["approval_id"]


def test_a_personal_call_is_decided_only_by_its_person(slack):
    world, path = slack.world, f"{slack.project}/agent-tool-approvals"
    ident = _ask(slack, world.hers)
    assert slack.ok("GET", path, who="bob") == {"approvals": [], "next_offset": None}
    (shown,) = slack.ok("GET", f"{path}?status=pending", who="alice")["approvals"]
    assert shown["approval_id"] == ident
    assert (shown["connector_name"], shown["exposed_name"]) == ("Slack", SLACK_POST)
    assert (shown["connection_principal_kind"], shown["status"]) == ("user_delegated", "pending")
    assert shown["owner_display_name"] == "Alice"
    assert shown["required_approver_id"] == shown["delegating_user_id"] == world.alice["id"]
    assert shown["args_preview"]["arguments"]["text"] == "say hello, password=[redacted]"
    assert shown["taint_labels"] == []

    decide = f"{path}/{ident}/decide"
    body = {"decision": "approve", "expected_args_sha256": shown["args_sha256"]}
    for other in ("bob", "owner"):
        slack.refused(409, "approver_not_delegator", "POST", decide, body, other)
    wrong = {**body, "expected_args_sha256": "0" * 64}
    slack.refused(409, "mcp_digest_mismatch", "POST", decide, wrong, "alice")
    done = slack.ok("POST", decide, {**body, "reason": "fine"}, "alice")
    assert (done["status"], done["decided_by"]) == ("approved", world.alice["id"])
    slack.refused(409, "mcp_state_conflict", "POST", decide, body, "alice")
    assert slack.ok("GET", path)["approvals"] == []
    assert len(slack.ok("GET", f"{path}?status=approved")["approvals"]) == 1


def test_a_service_call_is_the_owners_and_an_agent_never_decides(slack):
    world, path = slack.world, f"{slack.project}/agent-tool-approvals"
    ident = _ask(slack, world.bot)
    assert slack.ok("GET", path, who="alice")["approvals"] == []
    (shown,) = slack.ok("GET", path)["approvals"]
    decide = f"{path}/{ident}/decide"
    body = {"decision": "deny", "expected_args_sha256": shown["args_sha256"]}
    slack.refused(409, "owner_only", "POST", decide, body, "alice")
    slack.refused(403, "owner_route_denied", "POST", decide, body, "agent")
    # The store itself refuses the agent that asked, whatever route it might come by.
    with pytest.raises(McpRefused) as caught:
        world.store.decide_call_approval(world.agent, world.project, ident, "self", body)
    assert caught.value.code == "self_approval"
    assert slack.ok("POST", decide, body)["status"] == "denied"


def test_a_lapsed_approval_cannot_be_decided(slack):
    path = f"{slack.project}/agent-tool-approvals"
    ident = _ask(slack, slack.world.bot)
    digest = slack.ok("GET", path)["approvals"][0]["args_sha256"]
    slack.world.age("mcp_call_approvals", "approval_id", ident, LONG_AGO)
    assert slack.ok("GET", path)["approvals"] == []
    (row,) = slack.ok("GET", f"{path}?status=expired")["approvals"]
    assert row["status"] == "expired"
    body = {"decision": "approve", "expected_args_sha256": digest}
    slack.refused(409, "approval_expired", "POST", f"{path}/{ident}/decide", body)
    slack.refused(422, "invalid_request", "GET", f"{path}?status=other")


def test_the_audit_lists_calls_and_refusals_without_their_content(chat):
    world, path = chat.world, f"{chat.project}/mcp-calls"
    chat.hub.call(READ, {"text": "private words"})
    chat.hub.refused("no_grant", "mcp_chat_unknown")
    page = chat.ok("GET", path)
    assert [(row["tool_name"], row["outcome"]) for row in page["calls"]] == [
        ("mcp_chat_unknown", "refused"), (READ, "succeeded"),
    ]  # fmt: skip
    refused, sent = page["calls"]
    assert (refused["refusal_code"], refused["connector_id"]) == ("no_grant", None)
    assert (sent["connection_principal_kind"], sent["connector_name"]) == (
        "service_account",
        "Chat",
    )
    assert (sent["acting_agent_id"], sent["upstream_tool_name"]) == (world.agent["id"], "read")
    assert re.fullmatch("[0-9a-f]{64}", sent["args_sha256"])
    assert "private words" not in json.dumps(page)
    assert "result" not in sent and "idempotency_key" not in sent

    def count(query):
        return len(chat.ok("GET", f"{path}?{query}")["calls"])

    connector = world.chat["connector_id"]
    assert count("outcome=refused") == count(f"connector_id={connector}") == 1
    assert count(f"agent_id={world.agent['id']}") == 2 and count("agent_id=nobody") == 0
    assert count(f"person_id={world.alice['id']}") == 0
    assert chat.ok("GET", f"{path}?limit=1")["next_offset"] == 1
    assert chat.ok("GET", f"{path}?limit=1&offset=1")["next_offset"] is None
    chat.refused(422, "invalid_request", "GET", f"{path}?outcome=other")


def test_a_granted_tool_runs_after_its_approval_and_is_audited(chat):
    ident = chat.hub.refused("approval_required", POST)["approval_id"]
    path = f"{chat.project}/agent-tool-approvals"
    digest = chat.ok("GET", path)["approvals"][0]["args_sha256"]
    assert chat.server.calls == []
    body = {"decision": "approve", "expected_args_sha256": digest}
    chat.ok("POST", f"{path}/{ident}/decide", body)
    assert chat.server.calls == []  # approving is not running
    assert chat.hub.call(POST)["outcome"] == "succeeded"
    (row,) = chat.ok("GET", f"{chat.project}/mcp-calls?outcome=succeeded")["calls"]
    assert row["approval_id"] == ident
    assert chat.ok("GET", f"{path}?status=consumed")["approvals"][0]["approval_id"] == ident


def test_the_fixture_broker_is_the_real_one(chat):
    answer = asyncio.run(asyncio.to_thread(chat.hub.wire.request, "ping", {}))
    assert answer == {"status": "ok"}
