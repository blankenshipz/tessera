"""``tessera mcp-connectors`` against the control API over a local store: every command, its output
and its exit code. The commands run in process; no socket is opened."""

from __future__ import annotations

import json
import re

import pytest
from test_mcp_connector_store import ARGS, HOST, POST, READ
from test_mcp_connectors_api import Api, built, built_chat, built_personal, place  # noqa: F401

from tessera_control import cli, mcp_connectors_cli
from tessera_control.mcp_idempotency import ROUTES


class Shell:
    """Runs commands with the owner's header file, through the API's test client."""

    def __init__(self, api, capsys):
        self.api, self.capsys, self.sent = api, capsys, []

    def transport(self, _origin, authorization):
        def send(method, path, body=None, key=None):
            self.sent.append((method, path))
            headers = {"Authorization": authorization, **({"Idempotency-Key": key} if key else {})}
            reply = self.api.client.request(method, path, headers=headers, json=body)
            return reply.status_code, reply.json()

        return send

    def __call__(self, *words, code=0):
        header = str(self.api.world.env.state / "owner.header")
        arguments = cli.parser().parse_args(["mcp-connectors", *words, "--owner-header", header])
        found = mcp_connectors_cli.run(arguments, self.transport)
        out, err = self.capsys.readouterr()
        assert found == code, out + err
        return json.loads(out) if out else json.loads(err.splitlines()[-1])


@pytest.fixture
def shell(built, place, capsys):  # noqa: F811
    return Shell(Api(place(built)), capsys)


@pytest.fixture
def chat(built_chat, place, capsys):  # noqa: F811
    return Shell(Api(place(built_chat)), capsys)


@pytest.fixture
def slack(built_personal, place, capsys):  # noqa: F811
    api = Api(place(built_personal), ("post_message", "list_channels"))
    return Shell(api, capsys)


CUSTOM = ("register", "--slug", "chat", "--display-name", "Chat", "--auth-mode", "none",
          "--endpoint-url", f"https://{HOST}/mcp", "--egress-host", HOST)  # fmt: skip


def test_a_connector_from_registration_to_revocation(shell):
    made = shell(*CUSTOM)
    ident = made["connector_id"]
    assert made["state"] == "draft"
    assert shell("test", ident)["ok"] is True
    admitted = shell(
        "admit", ident, "--expected-revision", str(made["revision"]),
        "--expected-admission-digest", made["admission_digest"], "--acknowledge-data-flow",
    )  # fmt: skip
    assert admitted["state"] == "active"
    assert [row["connector_id"] for row in shell("list")["connectors"]] == [ident]
    (snapshot,) = shell("snapshots", ident)["snapshots"]
    reviewed = shell(
        "review", ident, snapshot["snapshot_id"], "--decision", "approve", "--reason", "read it",
        "--expected-catalog-sha256", snapshot["upstream_catalog_sha256"],
    )  # fmt: skip
    assert reviewed["status"] == "approved"
    policy = ("set-policy", ident, "--tool", "read=read_only", "--tool",
              "post=write_external,relaxed", "--expected-revision",
              str(shell("show", ident)["revision"]))  # fmt: skip
    refused = shell(*policy, code=1)
    assert (refused["status"], refused["body"]["code"]) == (409, "tool_policy_loosening")
    assert len(shell(*policy, "--confirm-loosening")["tools"]) == 2
    revision = str(shell("show", ident)["revision"])
    ended = shell("revoke", ident, "--expected-revision", revision, "--reason", "closing")
    assert ended["state"] == "revoked"


def test_a_catalog_entry_is_registered_by_key(shell):
    assert shell("register", "--catalog-key", "slack")["auth_mode"] == "oauth_pkce"


def test_signing_in_connections_and_their_grants(slack):
    api, world = slack.api, slack.api.world
    flow = slack("sign-in", world.slack, "--principal-kind", "service_account")
    state = flow["authorization_url"].split("state=")[1].split("&")[0]
    api.callback(state)
    listed = slack("connections", "--connector-id", world.slack)["connections"]
    assert len(listed) == 3
    done = slack("confirm-sign-in", flow["flow_id"], "--expected-account-label", "ada@chat")
    assert done["state"] == "active"
    project = ("--project-id", world.project)
    grant = slack(
        "grant", *project, "--agent-principal-id", world.agent["id"], "--connection-id",
        done["connection_id"], "--tool-class", "read_only", "--max-effect-class", "read_only",
        "--max-calls-per-day", "3", "--allow-unattended", "--expires-at", "2027-06-01T00:00:00Z",
    )  # fmt: skip
    assert (grant["tool_class"], grant["allow_unattended"]) == ("read_only", True)
    active = slack("grants", *project, "--status", "active")["grants"]
    assert len(active) == 3
    ended = slack("revoke-grant", grant["grant_id"], *project, "--reason", "done")
    assert ended["status"] == "revoked"
    gone = slack("revoke-connection", done["connection_id"], "--reason", "done")
    assert (gone["state"], gone["upstream_revocation"]) == ("revoked", "succeeded")


def test_approvals_and_the_audit(chat):
    world = chat.api.world
    project = ("--project-id", world.project)
    asked = world.ask(world.granted)
    (waiting,) = chat("approvals", *project)["approvals"]
    assert (waiting["approval_id"], waiting["exposed_name"]) == (asked["approval_id"], POST)
    decide = ("decide", asked["approval_id"], *project, "--decision", "deny", "--reason", "no")
    refused = chat(*decide, "--expected-args-sha256", "0" * 64, code=1)
    assert refused["body"]["code"] == "mcp_digest_mismatch"
    assert chat(*decide, "--expected-args-sha256", ARGS)["status"] == "denied"
    chat.api.hub.call(READ)
    (call,) = chat("calls", *project, "--outcome", "succeeded")["calls"]
    assert call["tool_name"] == READ


def test_errors_are_one_json_object(shell):
    missing = shell("show", "nothing", code=1)
    assert (missing["status"], missing["body"]["code"]) == (404, "not_found")
    incomplete = shell("register", "--slug", "chat", code=2)
    assert "Invalid arguments" in incomplete["error"]
    shell("register", "--catalog-key", "slack", "--auth-mode", "none", code=2)
    assert shell.sent == [("GET", "/mcp-connectors/nothing")]


@pytest.mark.parametrize(
    "words",
    [
        ("set-policy", "c", "--expected-revision", "1", "--tool", "read=harmless"),
        ("set-policy", "c", "--expected-revision", "1", "--tool", "read_only"),
        ("register", "--slug", "chat", "--egress-host", "host.example:80"),
        ("register", "--slug", "chat", "--catalog-key", "slack"),
        ("admit", "c", "--expected-revision", "1", "--expected-admission-digest", "d"),
        ("grant", "--project-id", "p", "--token", "synthetic"),
    ],
)
def test_bad_arguments_are_refused_before_anything_is_sent(shell, words):
    with pytest.raises(SystemExit) as caught:
        shell(*words)
    assert caught.value.code == 2 and shell.sent == []


def test_every_signed_in_route_has_a_command():
    parser = cli.parser()
    common = ["--owner-header", "/unused"]
    project = ["--project-id", "p"]
    commands = [
        ["list"], ["show", "c"], ["register", "--catalog-key", "slack"], ["test", "c"],
        ["admit", "c", "--expected-revision", "1", "--expected-admission-digest", "d",
         "--acknowledge-data-flow"],
        ["revoke", "c", "--expected-revision", "1", "--reason", "r"], ["snapshots", "c"],
        ["review", "c", "s", "--decision", "reject", "--expected-catalog-sha256", "d",
         "--reason", "r"],
        ["set-policy", "c", "--expected-revision", "1", "--tool", "t=read_only"],
        ["connections"], ["revoke-connection", "l", "--reason", "r"],
        ["connect", "c", "--principal-kind", "service_account", "--account-label", "a"],
        ["confirm-connection", "l", "--expected-account-label", "a"],
        ["sign-in", "c", "--principal-kind", "service_account"],
        ["confirm-sign-in", "f", "--expected-account-label", "a"], ["grants", *project],
        ["grant", *project, "--agent-principal-id", "a", "--connection-id", "l", "--tool-name",
         "t", "--max-effect-class", "read_only", "--max-calls-per-day", "1", "--expires-at", "e"],
        ["revoke-grant", "g", *project, "--reason", "r"], ["approvals", *project],
        ["decide", "a", *project, "--decision", "deny", "--expected-args-sha256", "d"],
        ["calls", *project],
    ]  # fmt: skip
    built_calls = [
        mcp_connectors_cli.connectors_call(parser.parse_args(["mcp-connectors", *words, *common]))
        for words in commands
    ]
    routes = [(route.method, re.sub(r"\{[^}]*\}", "[^/]+", route.path)) for route in ROUTES]
    reached = set()
    for call in built_calls:
        path = call.path.split("?")[0]
        (found,) = [r for r in routes if r[0] == call.method and re.fullmatch(r[1], path)]
        reached.add(found)
    assert set(routes) - reached == {("GET", "/mcp-oauth/callback")}


def test_serve_refuses_a_bad_sign_in_origin(tmp_path, capsys):
    words = ["serve", "--state-dir", str(tmp_path), "--port", "8765", "--check-config"]
    assert cli.main([*words, "--mcp-oauth-origin", "http://host.example"]) == 2
    assert "--mcp-oauth-origin" in "".join(capsys.readouterr())
