"""Registering a connection that does not sign in with OAuth: over HTTP and on the command line,
from a pending record to a call and its end, who may do it, and what is never kept or shown.

The control API and the broker are real; the MCP server is scripted. No network and no secret."""

from __future__ import annotations

import json
import logging

import pytest
from test_mcp_connector_store import HOST, READ, SHA
from test_mcp_connectors_api import (  # noqa: F401 - fixtures
    CUSTOM,
    Api,
    api,
    built,
    built_personal,
    place,
    slack,
)
from test_mcp_connectors_cli import Shell

from tessera_control import cli, mcp_connectors_cli
from tessera_control.mcp_connector_store import McpRefused, _check_endpoint
from tessera_mcp_broker import UnavailableCustody

PATH = "/mcp-connections"
LABEL = "docs-bot@chat"
CONFIRM = {"expected_account_label": LABEL}
KEK, BLOB = "kek-marker", "d" * 64
SECRET = {"secret_version": 1, "kek_id": KEK, "secret_blob_sha256": BLOB}
TOKEN = "synthetic-plaintext-token-never-kept"


def _body(connector, **changes):
    return {"connector_id": connector["connector_id"], "principal_kind": "service_account",
            "external_account_label": LABEL, **changes}  # fmt: skip


def _confirm(link):
    return f"{PATH}/{link['connection_id']}/confirm"


def _audit(world):
    """The audit entries of connections, oldest first, with who made them."""
    return [
        (row["event_type"], row["actor_principal_id"], json.loads(row["payload_json"]))
        for row in world.env.query(
            "SELECT * FROM operator_audit_events WHERE event_type LIKE 'mcp.connection_%' "
            "ORDER BY rowid"
        )
    ]


@pytest.fixture
def custom(api):  # noqa: F811
    """An admitted custom connector that needs no credential."""
    return api.add(CUSTOM)


@pytest.fixture
def token_connector(api):  # noqa: F811
    return api.add({**CUSTOM, "slug": "sealed", "auth_mode": "static_token"})


# -- from a record to a call --------------------------------------------------------------------


def test_a_connection_without_a_credential_works_from_creation_to_revocation(api, custom):  # noqa: F811
    ident, world = custom["connector_id"], api.world
    assert api.ok("POST", f"/mcp-connectors/{ident}/test", {})["ok"] is True
    api.review(ident)
    api.ok("PUT", *api.policy(ident, ("read", "read_only", "default")))

    made = api.ok("POST", PATH, _body(custom, granted_scopes=["docs:read"]), status=201)
    assert (made["state"], made["principal_kind"], made["connector_id"]) == (
        "pending", "service_account", ident,
    )  # fmt: skip
    assert (made["external_account_label"], made["granted_scopes"]) == (LABEL, ["docs:read"])
    assert (made["owner_principal_id"], made["secret_expires_at"]) == (None, None)
    link = made["connection_id"]
    assert api.links()[link]["state"] == "pending"

    grants, grant = f"{api.project}/mcp-grants", api.grant_body(link, READ)
    api.refused(409, "connection_not_active", "POST", grants, grant)
    done = api.ok("POST", _confirm(made), CONFIRM)
    assert (done["state"], done["confirmed_at"] is not None) == ("active", True)
    assert api.links()[link]["state"] == "active"

    granted = api.ok("POST", grants, grant, status=201)
    assert granted["agent_principal_id"] == world.agent["id"]
    api.hub.call(READ)
    (call,) = api.ok("GET", f"{api.project}/mcp-calls")["calls"]
    assert (call["connection_id"], call["outcome"]) == (link, "succeeded")
    assert api.server.tokens == {None}  # the server was sent no credential
    assert len(api.server.calls) == 1

    ended = api.ok("POST", f"{PATH}/{link}/revoke", {"reason": "done"})
    assert (ended["state"], ended["revoked_grants"]) == ("revoked", 1)
    assert ended["upstream_revocation"] == "not_attempted"
    api.hub.refused("connection_not_active", READ)
    api.refused(409, "mcp_state_conflict", "POST", _confirm(made), CONFIRM)


def test_a_sealed_token_is_recorded_but_the_broker_does_not_open_it(api, token_connector):  # noqa: F811
    api.hub.custody = UnavailableCustody()  # what ``tessera_mcp_broker serve`` runs with
    secret = {**SECRET, "secret_expires_at": "2027-06-01T02:00:00+02:00"}
    made = api.ok("POST", PATH, _body(token_connector, secret=secret), status=201)
    assert made["secret_expires_at"] == "2027-06-01T00:00:00.000000Z"
    assert api.ok("POST", _confirm(made), CONFIRM)["state"] == "active"
    test = f"/mcp-connectors/{token_connector['connector_id']}/test"
    result = api.ok("POST", test, {"connection_id": made["connection_id"]})
    assert (result["ok"], result["error"]) == (False, "custody_unavailable")
    assert api.server.requests == []


def test_the_account_is_confirmed_by_its_exact_label(api, custom):  # noqa: F811
    made = api.ok("POST", PATH, _body(custom), status=201)
    other = {"expected_account_label": LABEL.upper()}
    api.refused(409, "external_account_mismatch", "POST", _confirm(made), other)
    assert api.links()[made["connection_id"]]["state"] == "pending"
    api.refused(404, "not_found", "POST", f"{PATH}/missing/confirm", CONFIRM)
    api.ok("POST", _confirm(made), CONFIRM)
    api.refused(409, "mcp_state_conflict", "POST", _confirm(made), CONFIRM)


# -- who may ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("who", "status", "code"),
    [
        ("alice", 409, "owner_only"),
        ("agent", 403, "owner_route_denied"),
        ("worker", 403, "owner_route_denied"),
        (None, 401, "unauthorized"),
    ],
)
def test_only_the_root_owner_registers_and_confirms(api, custom, who, status, code):  # noqa: F811
    api.headers["worker"] = {"Authorization": "Bearer worker-token"}
    made = api.ok("POST", PATH, _body(custom), status=201, key="made")
    recorded = _audit(api.world)
    for kind in ("service_account", "user_delegated"):
        api.refused(status, code, "POST", PATH, _body(custom, principal_kind=kind), who)
    api.refused(status, code, "POST", PATH, _body(custom), who, "made")  # the owner's key
    api.refused(status, code, "POST", _confirm(made), CONFIRM, who)
    api.refused(status, code, "POST", f"{PATH}/missing/confirm", CONFIRM, who)
    assert _audit(api.world) == recorded
    assert {item["state"] for item in api.links().values()} == {"pending"}


def test_a_personal_connection_is_not_made_this_way(api, custom):  # noqa: F811
    """A custom connector has none; the catalog's connectors sign in with OAuth (below)."""
    body = _body(custom, principal_kind="user_delegated")
    api.refused(409, "user_delegated_unavailable", "POST", PATH, body)
    assert api.links() == {}


# -- repeats ------------------------------------------------------------------------------------


def test_a_repeated_key_makes_nothing_new_and_a_missing_one_is_refused(api, custom):  # noqa: F811
    body = _body(custom)
    made = api.ok("POST", PATH, body, status=201, key="c")
    assert api.ok("POST", PATH, body, status=201, key="c") == made
    api.refused(409, "conflict", "POST", PATH, {**body, "external_account_label": "x"}, key="c")
    done = api.ok("POST", _confirm(made), CONFIRM, key="c")
    assert api.ok("POST", _confirm(made), CONFIRM, key="c") == done
    other = {"expected_account_label": "x"}
    api.refused(409, "conflict", "POST", _confirm(made), other, key="c")
    assert len(api.links()) == 1
    assert [event for event, _, _ in _audit(api.world)] == [
        "mcp.connection_created", "mcp.connection_confirmed",
    ]  # fmt: skip
    for path, sent in ((PATH, body), (_confirm(made), CONFIRM)):
        reply = api.client.post(path, headers=api.headers["owner"], json=sent)
        assert (reply.status_code, reply.json()["code"]) == (400, "invalid_request")
    assert len(api.links()) == 1


# -- what is refused ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"token": TOKEN},
        {"secret": TOKEN},
        {"secret": {**SECRET, "token": TOKEN}},
        {"secret": {"secret_version": 1}},
        {"secret": {**SECRET, "secret_version": 0}},
        {"secret": {**SECRET, "secret_blob_sha256": TOKEN}},
        {"principal_kind": "owner"},
        {"principal_kind": None},
        {"external_account_label": " "},
        {"external_account_hash": "short"},
        {"granted_scopes": "docs:read"},
        {"owner_principal_id": "someone"},
        {"state": "active"},
    ],
)
def test_a_connection_body_is_closed(api, token_connector, change, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    body = {**_body(token_connector, secret=SECRET), **change}
    reply = api.send("POST", PATH, body)
    assert (reply.status_code, reply.json()["code"]) == (422, "invalid_request")
    assert TOKEN not in reply.text and TOKEN not in caplog.text
    assert api.links() == {} and _audit(api.world) == []


def test_a_secret_goes_with_a_connector_that_needs_one(api, custom, token_connector):  # noqa: F811
    api.refused(400, "invalid_request", "POST", PATH, _body(custom, secret=SECRET))
    api.refused(400, "invalid_request", "POST", PATH, _body(token_connector))
    late = {**SECRET, "secret_expires_at": "tomorrow"}
    api.refused(400, "invalid_request", "POST", PATH, _body(token_connector, secret=late))
    assert api.links() == {}


def test_an_oauth_connector_still_needs_its_sign_in(slack):  # noqa: F811
    before, connector = slack.links(), {"connector_id": slack.world.slack}
    for kind in ("service_account", "user_delegated"):
        for secret in ({}, {"secret": SECRET}):
            body = _body(connector, principal_kind=kind, **secret)
            slack.refused(409, "mcp_state_conflict", "POST", PATH, body)
    pending, _ = slack.start(slack.world.slack)
    slack.refused(409, "mcp_state_conflict", "POST", _confirm(pending), CONFIRM)
    after = slack.links()
    assert after.pop(pending["connection_id"])["state"] == "pending"
    assert after == before


@pytest.mark.parametrize("state", ["draft", "quarantined", "revoked"])
def test_a_connector_out_of_use_takes_no_connection(api, state):  # noqa: F811
    connector = api.add(CUSTOM, admit=state != "draft")
    ident, store = connector["connector_id"], api.world.store
    if state == "quarantined":
        change = {"state": state, "reason": "r"}
        store.move_connector(api.world.owner, ident, api.world.key(), change)
    if state == "revoked":
        store.revoke_connector(api.world.owner, ident, api.world.key(), {"reason": "r"})
    refusal = api.refused(409, "mcp_state_conflict", "POST", PATH, _body(connector))
    assert state in refusal["detail"]
    api.refused(404, "not_found", "POST", PATH, _body({"connector_id": "missing"}))
    assert api.links() == {}


# -- the endpoint -------------------------------------------------------------------------------


def _rewrite(world, ident, table="mcp_connectors", **columns):
    """Change a fixed record behind the store's back; a trigger forbids it otherwise."""
    name = f"{table}_fixed"
    sql = world.env.query("SELECT sql FROM sqlite_schema WHERE name=?", name)[0][0]
    world.env.execute(f"DROP TRIGGER {name}")
    for column, value in columns.items():
        world.env.execute(f"UPDATE {table} SET {column}=? WHERE connector_id=?", value, ident)
    world.env.execute(sql)


def _policy(*hosts, port=443):
    return json.dumps([{"host": host, "port": port} for host in hosts])


BAD_RECORDS = {
    "plain http": {"endpoint_url": f"http://{HOST}/mcp"},
    "port": {"endpoint_url": f"https://{HOST}:8443/mcp"},
    "credentials": {"endpoint_url": f"https://user:pass@{HOST}/mcp"},
    "fragment": {"endpoint_url": f"https://{HOST}/mcp#x"},
    "other host": {"endpoint_url": "https://other.example/mcp"},
    "loopback": {
        "endpoint_url": "https://127.0.0.1/mcp", "egress_policy_json": _policy("127.0.0.1"),
    },
    "metadata address": {
        "endpoint_url": "https://169.254.169.254/", "egress_policy_json": _policy(HOST),
    },
    "IPv6": {"endpoint_url": "https://[::1]/mcp"},
    "short address": {"endpoint_url": "https://127.1/", "egress_policy_json": _policy("127.1")},
    "localhost": {
        "endpoint_url": "https://localhost/", "egress_policy_json": _policy("localhost"),
    },
    "policy port": {"egress_policy_json": _policy(HOST, port=8443)},
    "wider policy": {"egress_policy_json": _policy(HOST, "more.example")},
    "empty policy": {"egress_policy_json": "[]"},
    "not a policy": {"egress_policy_json": "1"},
}  # fmt: skip


@pytest.mark.parametrize("change", BAD_RECORDS.values(), ids=BAD_RECORDS)
def test_a_stored_endpoint_is_checked_again(api, custom, change):  # noqa: F811
    _rewrite(api.world, custom["connector_id"], **change)
    refusal = api.refused(409, "invalid_record", "POST", PATH, _body(custom))
    assert "user:pass" not in refusal["detail"]
    assert api.links() == {} and _audit(api.world) == []


def test_an_approved_snapshot_of_other_hosts_stops_a_connection(api, custom):  # noqa: F811
    ident = custom["connector_id"]
    api.ok("POST", f"/mcp-connectors/{ident}/test", {})
    api.review(ident)
    query = "SELECT server_info_json FROM mcp_tool_snapshots WHERE connector_id=?"
    about = json.loads(api.world.env.query(query, ident)[0][0])
    about["tls_host_set"] = ["other.example"]
    _rewrite(api.world, ident, "mcp_tool_snapshots", server_info_json=json.dumps(about))
    api.refused(409, "invalid_record", "POST", PATH, _body(custom))
    assert api.links() == {}


def _approve_snapshot(client, ident):
    client.ok("POST", f"/mcp-connectors/{ident}/test", {})
    client.review(ident)


BAD_SNAPSHOTS = {
    "not an object": "[]",
    "a number": "1",
    "null": "null",
    "no host set": "{}",
    "null host set": '{"tls_host_set": null}',
    "text host set": json.dumps({"tls_host_set": HOST}),
    "object host set": json.dumps({"tls_host_set": {HOST: 1}}),
    "mixed host set": json.dumps({"tls_host_set": [HOST, 1]}),
    "nested host set": json.dumps({"tls_host_set": [[HOST]]}),
}


@pytest.mark.parametrize("about", BAD_SNAPSHOTS.values(), ids=BAD_SNAPSHOTS)
def test_a_malformed_approved_snapshot_is_refused_at_both_steps(api, custom, about):  # noqa: F811
    ident = custom["connector_id"]
    _approve_snapshot(api, ident)
    made = api.ok("POST", PATH, _body(custom), status=201)
    recorded = _audit(api.world)
    _rewrite(api.world, ident, "mcp_tool_snapshots", server_info_json=about)
    api.refused(409, "invalid_record", "POST", PATH, _body(custom))
    api.refused(409, "invalid_record", "POST", _confirm(made), CONFIRM)
    assert {link: item["state"] for link, item in api.links().items()} == {
        made["connection_id"]: "pending",
    }
    assert _audit(api.world) == recorded


@pytest.mark.parametrize("about", [*BAD_SNAPSHOTS.values(), "", "{", None])
def test_an_unreadable_snapshot_is_an_invalid_record(about):
    with pytest.raises(McpRefused) as caught:
        _check_endpoint(_row(), {"server_info_json": about})
    assert caught.value.code == "invalid_record"


# -- what changed between the two steps ---------------------------------------------------------


@pytest.mark.parametrize("change", BAD_RECORDS.values(), ids=BAD_RECORDS)
def test_a_stored_endpoint_is_checked_again_at_confirmation(api, custom, change):  # noqa: F811
    made = api.ok("POST", PATH, _body(custom), status=201)
    before = api.world.env.query(
        "SELECT endpoint_url, egress_policy_json FROM mcp_connectors WHERE connector_id=?",
        custom["connector_id"],
    )[0]
    _rewrite(api.world, custom["connector_id"], **change)
    refusal = api.refused(409, "invalid_record", "POST", _confirm(made), CONFIRM, key="k")
    assert "user:pass" not in refusal["detail"]
    assert api.links()[made["connection_id"]]["state"] == "pending"
    # A refusal is not recorded under the key, so the same request works once the record does.
    _rewrite(api.world, custom["connector_id"], endpoint_url=before[0],
             egress_policy_json=before[1])  # fmt: skip
    assert api.ok("POST", _confirm(made), CONFIRM, key="k")["state"] == "active"


def test_a_snapshot_of_other_hosts_stops_a_confirmation(api, custom):  # noqa: F811
    ident = custom["connector_id"]
    made = api.ok("POST", PATH, _body(custom), status=201)  # before any snapshot was approved
    _approve_snapshot(api, ident)
    about = json.dumps({"tls_host_set": ["other.example"]})
    _rewrite(api.world, ident, "mcp_tool_snapshots", server_info_json=about)
    api.refused(409, "invalid_record", "POST", _confirm(made), CONFIRM)
    assert api.links()[made["connection_id"]]["state"] == "pending"


def _out_of_use(world, ident, state):
    if state == "revoked":
        world.store.revoke_connector(world.owner, ident, world.key(), {"reason": "r"})
    else:
        change = {"state": state, "reason": "r"}
        world.store.move_connector(world.owner, ident, world.key(), change)


@pytest.mark.parametrize(("state", "left"), [("quarantined", "pending"), ("revoked", "revoked")])
def test_a_connector_out_of_use_stops_a_confirmation(api, custom, state, left):  # noqa: F811
    made = api.ok("POST", PATH, _body(custom), status=201)
    _out_of_use(api.world, custom["connector_id"], state)
    api.refused(409, "mcp_state_conflict", "POST", _confirm(made), CONFIRM)
    assert api.links()[made["connection_id"]]["state"] == left


def test_a_degraded_connector_still_takes_a_confirmation(api, custom):  # noqa: F811
    made = api.ok("POST", PATH, _body(custom), status=201)
    _out_of_use(api.world, custom["connector_id"], "degraded")
    assert api.ok("POST", _confirm(made), CONFIRM)["state"] == "active"


def test_a_repeated_confirmation_is_answered_from_the_record(api, custom):  # noqa: F811
    """The recorded answer comes before the checks, which only a new confirmation meets."""
    made = api.ok("POST", PATH, _body(custom), status=201)
    done = api.ok("POST", _confirm(made), CONFIRM, key="k")
    recorded = _audit(api.world)
    _out_of_use(api.world, custom["connector_id"], "quarantined")
    _rewrite(api.world, custom["connector_id"], egress_policy_json="[]")
    assert api.ok("POST", _confirm(made), CONFIRM, key="k") == done
    assert _audit(api.world) == recorded


def _row():
    from tessera_mcp_broker.ssrf import allowlist_sha256

    policy = [{"host": HOST, "port": 443}]
    return {"endpoint_url": f"https://{HOST}/mcp", "egress_policy_json": json.dumps(policy),
            "egress_policy_sha256": allowlist_sha256(policy)}  # fmt: skip


def test_the_hosts_are_those_of_the_approved_snapshot():
    row = _row()
    _check_endpoint(row, None)
    _check_endpoint(row, {"server_info_json": json.dumps({"tls_host_set": [HOST]})})
    for pinned in ([], ["other.example"], [HOST, "other.example"]):
        with pytest.raises(McpRefused) as caught:
            _check_endpoint(row, {"server_info_json": json.dumps({"tls_host_set": pinned})})
        assert caught.value.code == "invalid_record"


# -- the audit ----------------------------------------------------------------------------------


def test_each_step_is_audited_and_nothing_secret_is_kept(api, token_connector, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    world, owner = api.world, api.world.owner["id"]
    api.send("POST", PATH, {**_body(token_connector, secret=SECRET), "token": TOKEN})
    body = _body(token_connector, secret=SECRET, external_account_hash=SHA)
    link = api.ok("POST", PATH, body, status=201)
    api.ok("POST", _confirm(link), CONFIRM)
    api.ok("POST", f"{PATH}/{link['connection_id']}/revoke", {"reason": "done"})

    entries = _audit(world)
    steps = [event.removeprefix("mcp.connection_") for event, _, _ in entries]
    # Taking an active connection out of use comes before the broker is asked to revoke.
    assert steps == ["created", "confirmed", "state_changed", "revoked"]
    for _, actor, payload in entries:
        assert (actor, payload["connection_id"]) == (owner, link["connection_id"])
    assert entries[0][2]["principal_kind"] == "service_account"
    assert entries[1][2]["secret_version"] == 1
    assert entries[3][2]["reason"] == "done"
    text = json.dumps(entries) + caplog.text
    for private in (KEK, BLOB, SHA, LABEL, TOKEN):
        assert private not in text
    for file in world.env.state.glob("tessera.sqlite3*"):
        assert TOKEN.encode() not in file.read_bytes()


# -- the command line ---------------------------------------------------------------------------


@pytest.fixture
def shell(built, place, capsys):  # noqa: F811
    return Shell(Api(place(built)), capsys)


def test_the_commands_register_confirm_and_end_a_connection(shell):
    ident = shell.api.add(CUSTOM)["connector_id"]
    made = shell("connect", ident, "--principal-kind", "service_account", "--account-label", LABEL,
                 "--granted-scope", "a", "--granted-scope", "b")  # fmt: skip
    assert (made["state"], made["granted_scopes"]) == ("pending", ["a", "b"])
    link = made["connection_id"]
    wrong = shell("confirm-connection", link, "--expected-account-label", "x", code=1)
    assert wrong["body"]["code"] == "external_account_mismatch"
    done = shell("confirm-connection", link, "--expected-account-label", LABEL)
    assert done["state"] == "active"
    (listed,) = shell("connections", "--connector-id", ident)["connections"]
    assert listed["connection_id"] == link
    assert shell("revoke-connection", link, "--reason", "r")["state"] == "revoked"


def _call(*words):
    arguments = cli.parser().parse_args(["mcp-connectors", *words, "--owner-header", "/unused"])
    return mcp_connectors_cli.connectors_call(arguments)


def test_the_commands_send_the_fields_of_their_routes():
    connect = ("connect", "c1", "--principal-kind", "service_account", "--account-label", LABEL)
    call = _call(*connect)
    assert (call.method, call.path, call.write) == ("POST", PATH, True)
    assert call.body == _body({"connector_id": "c1"})
    sealed = ("--secret-version", "1", "--kek-id", KEK, "--secret-blob-sha256", BLOB,
              "--secret-expires-at", "t")  # fmt: skip
    call = _call(*connect, "--account-hash", SHA, "--granted-scope", "a", *sealed)
    assert call.body == {
        **_body({"connector_id": "c1"}), "external_account_hash": SHA, "granted_scopes": ["a"],
        "secret": {**SECRET, "secret_expires_at": "t"},
    }  # fmt: skip
    call = _call("confirm-connection", "l/1", "--expected-account-label", LABEL)
    assert (call.method, call.path, call.write) == ("POST", f"{PATH}/l%2F1/confirm", True)
    assert call.body == CONFIRM


@pytest.mark.parametrize(
    "more",
    [("--secret-version", "1"), ("--kek-id", KEK, "--secret-blob-sha256", BLOB),
     ("--secret-expires-at", "t")],
)  # fmt: skip
def test_an_incomplete_secret_is_refused_before_anything_is_sent(shell, more):
    shell("connect", "c", "--principal-kind", "service_account", "--account-label", "a", *more,
          code=2)  # fmt: skip
    assert shell.sent == []


@pytest.mark.parametrize("option", ["--token", "--secret", "--password"])
def test_no_command_takes_a_token(shell, option):
    words = ("connect", "c", "--principal-kind", "service_account", "--account-label", "a")
    with pytest.raises(SystemExit) as caught:
        shell(*words, option, TOKEN)
    assert caught.value.code == 2 and shell.sent == []
