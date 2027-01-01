"""Owner access is decided by the authenticated principal, never by a header (ADR 0202).

Every control-API route is classified in the route access table (``route_access``); a route
added without a declaration fails ``test_every_route_is_classified``. Every ``owner`` route is
then called with each non-owner credential the control plane issues (a plain agent, an agent
holding a reasoning grant, an external-scope agent, a worker and a smoke-approver person
session): each call is refused with 403 ``owner_route_denied`` before the handler runs, and
``PRAGMA data_version`` (which moves only when another connection commits) proves a refused read
writes nothing. A refused write adds exactly its own denial record, and for an agent of a project
its one provenance record. A non-owner credential that
sends ``X-Tessera-Automation`` or ``X-Tessera-Delegation`` is refused with
``automation_label_not_owner`` on owner and ordinary routes alike. The owner, without any label,
still decides, and the label still only labels the decision.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient
from reasoning_grant_world import ReasoningGrant
from test_agent_authority import prepared  # noqa: F401
from test_get_routes_do_not_mutate import PARAMETER, _digests, _seed

from tessera_control import smoke_credentials
from tessera_control.api import create_app, principal
from tessera_control.approval_trust import (
    AUTOMATION_KEY,
    CLASS_OTHER_CREDENTIAL,
    CLASS_OWNER_AUTOMATION_LABELLED,
    CLASS_OWNER_AUTOMATION_UNVERIFIED,
    CLASS_OWNER_UNLABELLED,
    decision_class,
    require_decision_actor,
)
from tessera_control.route_access import (
    PERMISSIONS,
    access_table,
    iter_routes,
    route_permission,
    unclassified,
)
from tessera_control.store import Forbidden

DEST = "planner.local"
SCOPES = ["campaign:read", "campaign:submit", "snapshot:read", "artifact:read", "budget:read"]
OWNER_CLASSES = {CLASS_OWNER_UNLABELLED, CLASS_OWNER_AUTOMATION_LABELLED}
OWNER_CLASSES |= {CLASS_OWNER_AUTOMATION_UNVERIFIED, "human_session"}
SPOOFS = [
    {"X-Tessera-Automation": "tessera-cli:approve"},
    {"X-Tessera-Automation": "desktop-owner"},
    {"X-Tessera-Automation": "tessera-cli:approve", "X-Tessera-Delegation": "deleg_x"},
    {"X-Tessera-Delegation": "deleg_x"},
]


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _owner_header(state) -> dict[str, str]:
    return {"Authorization": (state / "owner.header").read_text().strip().split(": ", 1)[1]}


@pytest.fixture
def world(tmp_path):
    env = Env(tmp_path)
    campaign = env.submit()
    env.approve(campaign)
    env.agent(None, name="plain")
    env.agent(SCOPES, name="external")
    smoke = smoke_credentials.issue(env.state, env.project["id"], DEST)
    app = create_app(env.state)
    credentials = {
        "plain_agent": _bearer("synthetic-plain-token-" + "x" * 30),
        "external_agent": {
            **_bearer("synthetic-external-token-" + "x" * 30),
            "X-Agent-Destination": DEST,
        },
        "smoke_agent": {**_bearer(smoke["agent_token"]), "X-Agent-Destination": DEST},
        "worker": _bearer("worker-token"),
        "smoke_approver": _bearer(smoke["approver_token"]),
    }
    return env, app, TestClient(app, raise_server_exceptions=False), credentials


def _routes(app, permission: str) -> list[tuple[str, str]]:
    return sorted(key for key, value in access_table(app).items() if value == permission)


def _call(client, connection, method: str, path: str, headers: dict[str, str]):
    url = PARAMETER.sub(lambda m: _seed(connection, m.group(1)), path)
    headers = {**headers, "Idempotency-Key": "k-" + secrets.token_hex(6)}
    if method == "GET":
        return client.get(url, headers=headers)
    return client.request(method, url, headers=headers, json={})


# What a refused write may add: its denial records, which ``_refusals`` checks row by row.
DENIAL_AUDIT = {"operator_audit_events", "agent_provenance", "sqlite_sequence"}


# The credentials that are no agent of a project: their refusals have no agent provenance.
NOT_AGENTS = {"worker", "smoke_approver"}


def _denial_rows(watcher, audit_after: int, provenance_after: int):
    """The audit and provenance rows added since, each with its actor, project and command."""
    audit = [
        (event, decision, json.loads(payload), (actor, project, command))
        for event, decision, payload, actor, project, command in watcher.execute(
            "SELECT event_type, decision, payload_json, actor_principal_id, project_id, "
            "correlation_id FROM operator_audit_events WHERE cursor>? ORDER BY cursor",
            (audit_after,),
        )
    ]
    provenance = []
    for actor, project, envelope in watcher.execute(
        "SELECT actor_principal_id, project_id, envelope_json FROM agent_provenance "
        "WHERE sequence>? ORDER BY sequence",
        (provenance_after,),
    ):
        body = json.loads(envelope)
        link = (actor, project, body["correlation_id"])
        provenance.append((body["kind"], body["outcome"], body["error_code"], link))
    return audit, provenance


def _refusals(client, database, routes, headers, code: str, *, agent: bool = True):
    """Call each route; return (unexpected responses, routes that wrote other than one denial
    record for a write and nothing for a read, tables changed besides the denial audit).

    The denial of an ``agent`` of a project is one audit event and one provenance record of the
    same actor, project and command; that of any other credential is the audit event alone."""
    watcher = sqlite3.connect(database)
    seeding = sqlite3.connect(database)
    before_digests = _digests(watcher)
    wrong, wrote = [], []
    try:
        for method, path in routes:
            before = watcher.execute("PRAGMA data_version").fetchone()[0]
            last = watcher.execute(
                "SELECT (SELECT coalesce(max(cursor), 0) FROM operator_audit_events), "
                "(SELECT coalesce(max(sequence), 0) FROM agent_provenance)"
            ).fetchone()
            response = _call(client, seeding, method, path, headers)
            after = watcher.execute("PRAGMA data_version").fetchone()[0]
            body = (
                response.json()
                if response.headers.get("content-type", "").startswith("application/json")
                else {}
            )
            if response.status_code != 403 or body.get("code") != code:
                wrong.append((method, path, response.status_code, response.text[:120]))
            audit, provenance = _denial_rows(watcher, *last)
            if method == "GET":
                clean = after == before
            else:
                payload = {"method": method, "path": path}
                link = audit[0][3] if audit else None
                clean = audit == [("privileged.command_denied", "denied", payload, link)]
                record = ("permission", "denied", "permission_denied", link)
                clean = clean and provenance == ([record] if agent else [])
            if not clean:
                wrote.append((method, path))
        changed = {k for k, v in _digests(watcher).items() if before_digests.get(k) != v}
        changed -= DENIAL_AUDIT
    finally:
        watcher.close()
        seeding.close()
    return wrong, wrote, changed


# -- the table ------------------------------------------------------------------------------


def test_every_route_is_classified(world):
    _, app, _, _ = world
    table = access_table(app)
    assert len(table) > 300
    assert unclassified(app) == []
    assert set(table.values()) <= PERMISSIONS
    # Every worker route sits under the worker audience; nothing public needs a credential.
    assert {p for (_, p), v in table.items() if v == "public"} == {
        "/health",
        "/health/live",
        "/health/ready",
        # A provider returns a browser here; the single-use state is what it is checked by.
        "/mcp-oauth/callback",
    }


def test_known_owner_decisions_are_owner_routes(world):
    _, app, _, _ = world
    table = access_table(app)
    for key in [
        ("POST", "/credentials"),
        ("POST", "/people"),
        ("POST", "/projects/{project_id}/approval-delegations"),
        ("POST", "/projects/{project_id}/submission-approvals"),
        ("POST", "/projects/{project_id}/agent-authority-grants"),
        ("POST", "/projects/{project_id}/reasoning-admissions"),
        ("PUT", "/model-spend/limits"),
        ("POST", "/tasks/{task_id}/approve"),
    ]:
        assert table[key] == "owner", key
    # Approve stays reachable by a smoke approver (decided in the module), never by an agent.
    assert table[("POST", "/campaigns/{campaign_id}/approve")] == "decide_delegated"
    # The fold-cut builder (ADR 0342): agents propose and read; the owner still executes.
    assert table[("POST", "/data/fold-cuts")] == "propose"
    assert table[("POST", "/data/fold-cuts/plan")] == "read"
    assert table[("GET", "/data/fold-cuts/{plan_digest}")] == "read"
    assert table[("POST", "/data/cuts/{request_id}/execute")] == "owner"
    # Sealed windows by date (ADR 0345): a read.
    assert table[("GET", "/data/sealed-windows")] == "read"


def test_a_route_added_without_a_declaration_fails_the_sweep_and_is_owner_only(world):
    env, app, _, credentials = world
    from fastapi import Depends

    calls = []

    @app.post("/zz-undeclared")
    def undeclared(actor=Depends(principal)):  # noqa: B008 - a local test route
        calls.append(actor["kind"])
        return {"ok": True}

    assert unclassified(app) == [("POST", "/zz-undeclared")]
    client = TestClient(app, raise_server_exceptions=False)
    refused = client.post("/zz-undeclared", headers=credentials["plain_agent"], json={})
    assert refused.status_code == 403 and refused.json()["code"] == "owner_route_denied"
    assert calls == []
    assert client.post("/zz-undeclared", headers=_owner_header(env.state)).status_code == 200
    assert calls == ["local_owner"]


# -- non-owner credentials never reach an owner route ---------------------------------------


@pytest.mark.parametrize(
    "who", ["plain_agent", "external_agent", "smoke_agent", "worker", "smoke_approver"]
)
def test_owner_routes_refuse_every_non_owner_credential_before_the_handler(world, who):
    env, app, client, credentials = world
    owner_routes = _routes(app, "owner")
    assert len(owner_routes) > 100
    wrong, wrote, changed = _refusals(
        client,
        env.state / "tessera.sqlite3",
        owner_routes,
        credentials[who],
        "owner_route_denied",
        agent=who not in NOT_AGENTS,
    )
    assert wrong == []
    assert wrote == [] and changed == set()


@pytest.mark.parametrize("who", ["plain_agent", "external_agent", "worker"])
@pytest.mark.parametrize("spoof", range(len(SPOOFS)))
def test_a_spoofed_owner_label_is_refused_on_owner_routes(world, who, spoof):
    env, app, client, credentials = world
    wrong, wrote, changed = _refusals(
        client,
        env.state / "tessera.sqlite3",
        _routes(app, "owner"),
        {**credentials[who], **SPOOFS[spoof]},
        "automation_label_not_owner",
        agent=who not in NOT_AGENTS,
    )
    assert wrong == []
    assert wrote == [] and changed == set()


@pytest.mark.parametrize("who", ["plain_agent", "external_agent", "worker", "smoke_approver"])
def test_a_spoofed_owner_label_is_refused_on_ordinary_routes(world, who):
    env, app, client, credentials = world
    ordinary = [
        ("GET", "/me"),
        ("GET", "/projects/{project_id}"),
        ("GET", "/campaigns/{campaign_id}"),
        ("POST", "/projects/{project_id}/tasks"),
        ("POST", "/campaigns/{campaign_id}/cancel"),
        ("POST", "/campaigns/{campaign_id}/approve"),
        ("POST", "/projects/{project_id}/campaigns"),
    ]
    table = access_table(app)
    assert all(table[key] not in {None, "owner"} for key in ordinary)
    for spoof in SPOOFS:
        wrong, wrote, changed = _refusals(
            client,
            env.state / "tessera.sqlite3",
            ordinary,
            {**credentials[who], **spoof},
            "automation_label_not_owner",
            agent=who not in NOT_AGENTS,
        )
        assert wrong == []
        assert wrote == [] and changed == set()


def test_without_a_label_an_agent_still_reads_its_own_routes(world):
    env, _app, client, credentials = world
    me = client.get("/me", headers=credentials["plain_agent"])
    assert me.status_code == 200 and me.json()["kind"] == "agent"
    project = client.get(f"/projects/{env.project['id']}", headers=credentials["plain_agent"])
    assert project.status_code == 200


def test_decision_class_of_a_labelled_agent_is_never_an_owner_class():
    agent = {"kind": "agent", "role": "agent", AUTOMATION_KEY: "desktop-owner"}
    assert decision_class(agent) == CLASS_OTHER_CREDENTIAL
    worker = {"kind": "worker", "role": "agent", AUTOMATION_KEY: "tessera-cli:approve"}
    assert decision_class(worker) == CLASS_OTHER_CREDENTIAL
    with pytest.raises(Forbidden):
        require_decision_actor(agent, forbidden=Forbidden)


def test_live_principal_never_carries_a_label_onto_a_non_human_actor(world):
    env, _app, _client, _credentials = world
    from tessera_control.store import Store, _connect

    plain = env.plain.authenticate("synthetic-plain-token-" + "x" * 30)
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        live = Store._live_principal(connection, {**plain, AUTOMATION_KEY: "desktop-owner"})
    finally:
        connection.close()
    assert AUTOMATION_KEY not in live


# -- an agent holding a reasoning grant (ADR 0155) ------------------------------------------


@pytest.fixture
def reasoning_world(prepared):  # noqa: F811 - the imported fixture
    return ReasoningGrant(prepared, "claude-test-model")


def test_owner_routes_refuse_an_agent_holding_a_reasoning_grant(reasoning_world):
    grant = reasoning_world
    assert grant.read()["status"] == "active"
    app = grant.client.app
    for headers, code in [
        (grant.agent, "owner_route_denied"),
        ({**grant.agent, "X-Tessera-Automation": "desktop-owner"}, "automation_label_not_owner"),
    ]:
        wrong, wrote, changed = _refusals(
            grant.client, grant.state / "tessera.sqlite3", _routes(app, "owner"), headers, code
        )
        assert wrong == []
        assert wrote == [] and changed == set()


# -- the owner still decides, labelled or not -----------------------------------------------


def _approve(env, client, campaign, headers):
    body = {
        "expected_revision": campaign["revision"],
        "expected_spec_digest": campaign["spec_digest"],
    }
    return client.post(
        f"/campaigns/{campaign['id']}/approve",
        headers={**headers, "Idempotency-Key": "approve-" + secrets.token_hex(4)},
        json=body,
    )


@pytest.mark.real_owner_trust
@pytest.mark.parametrize(
    ("label", "expected"),
    [
        (None, CLASS_OWNER_UNLABELLED),
        ("tessera-cli:approve", CLASS_OWNER_AUTOMATION_LABELLED),
        ("desktop-owner", CLASS_OWNER_AUTOMATION_UNVERIFIED),
    ],
)
def test_the_owner_approves_by_principal_and_the_label_only_labels(tmp_path, label, expected):
    env = Env(tmp_path)
    campaign = env.submit()
    client = TestClient(create_app(env.state))
    headers = _owner_header(env.state)
    if label is not None:
        headers["X-Tessera-Automation"] = label
    response = _approve(env, client, campaign, headers)
    assert response.status_code == 200, response.text
    payload = env.events("campaign.approved")[-1]["payload"]
    assert payload["decision_class"] == expected
    assert payload["credential_kind"] == "local_owner"
    assert payload.get("automation_label") == label


@pytest.mark.real_owner_trust
def test_the_owner_still_runs_each_owner_family_without_a_label(tmp_path):
    env = Env(tmp_path)
    client = TestClient(create_app(env.state))
    owner = _owner_header(env.state)
    project = env.project["id"]

    def post(path, body):
        response = client.post(
            path, headers={**owner, "Idempotency-Key": secrets.token_hex(6)}, json=body
        )
        assert response.status_code in {200, 201}, (path, response.text)
        return response.json()

    expires = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    issued = post(
        "/credentials",
        {
            "token": "synthetic-issued-token-" + "x" * 30,
            "kind": "agent",
            "audience": "control",
            "project_id": project,
            "expires_at": expires,
        },
    )
    assert issued["kind"] == "agent"
    person_token = secrets.token_urlsafe(32)
    post(
        "/people",
        {
            "token": person_token,
            "label": "Reviewer",
            "expires_at": (datetime.now(UTC) + timedelta(days=3)).isoformat(),
        },
    )
    post(f"/projects/{project}/agent-loop/pause", {"reason": "owner pause"})
    from test_approval_delegations import terms

    delegation = post(
        f"/projects/{project}/approval-delegations",
        {"terms": terms(), "expires_at": (datetime.now(UTC) + timedelta(days=2)).isoformat()},
    )
    assert delegation["decision_class"] == CLASS_OWNER_UNLABELLED
    # An enrolled person's session is an owner principal too, and may label its own requests.
    person = {**_bearer(person_token), "X-Tessera-Automation": "person-helper"}
    me = client.get("/me", headers=person)
    assert me.status_code == 200 and me.json()["kind"] == "human_session"
    campaign = env.submit()
    approved = _approve(env, client, campaign, _bearer(person_token))
    assert approved.status_code == 200, approved.text
    assert env.events("campaign.approved")[-1]["payload"]["decision_class"] == "human_session"


def test_owner_classes_cover_only_owner_principals():
    for kind in ["agent", "worker"]:
        for label in [None, "desktop-owner", "tessera-cli:x"]:
            actor = {"kind": kind, "role": "agent"}
            if label:
                actor[AUTOMATION_KEY] = label
            assert decision_class(actor) not in OWNER_CLASSES


def test_route_permission_is_read_per_method(world):
    _, app, _, _ = world
    for path, route in iter_routes(app.routes):
        for method in route.methods or ():
            if method != "HEAD":
                assert route_permission(route, method) in PERMISSIONS, (method, path)


# -- the owner CLI ---------------------------------------------------------------------------


@pytest.mark.real_owner_trust
def test_an_owner_cli_pointed_at_an_agent_token_is_refused_not_labelled(tmp_path, capsys):
    """The CLI labels whatever credential its header file holds; the server, not the label,
    decides: an agent token with the CLI's label is refused and nothing is issued."""
    from test_cli_authority_issue_reasoning import _argv
    from test_reasoning_authority_grant import Bare

    from tessera_control import cli
    from tessera_control.agent_research_review import LocalTransport
    from tessera_control.authority_cli import run_authority

    world = Bare(tmp_path)
    world.header = tmp_path / "agent.header"
    world.header.write_text(f"Authorization: Bearer {world.token}\n")
    world.header.chmod(0o600)
    replies = []

    class InProcess(LocalTransport):
        def __call__(self, method, path, body=None, key=None):
            headers = self.request_headers(key)
            assert headers["X-Tessera-Automation"] == "operator-first-call"
            response = world.client.request(method, path, json=body, headers=headers)
            replies.append((response.status_code, response.json()))
            return response.status_code, response.json()

    code = run_authority(cli.parser().parse_args(_argv(world)), InProcess)
    assert code != 0
    assert replies == [
        (403, {"detail": replies[0][1]["detail"], "code": "automation_label_not_owner"})
    ]
    assert world.rows("SELECT * FROM agent_authority_grants") == []
    capsys.readouterr()
