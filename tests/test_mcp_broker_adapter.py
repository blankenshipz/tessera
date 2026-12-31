"""The MCP broker adapter end to end: preview, approval, commit, replay, drift, taint, sync and
the manifest beside the platform's. The broker is the real ``BrokerService`` behind its line
protocol; only the HTTP transport is a scripted server. No network, provider or real secret."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from test_mcp_connector_store import HOST, LONG_AGO, POST, READ, SCHEMA, World

from tessera_control.agent_tool_preview import CallContext, commit, preview
from tessera_control.egress_journal import reconcile_mcp_egress
from tessera_control.mcp_args_preview import REDACTED, arguments_preview
from tessera_control.mcp_broker_adapter import (
    McpBrokerAdapter,
    RecordedRunContext,
    RunContext,
    _result_of,
    connector_manifest,
    mount_connector,
    sync_connector,
)
from tessera_control.mcp_broker_client import BrokerFailure, McpBrokerWire, unix_exchange
from tessera_control.mcp_connector_store import MAX_RESULT_BYTES, McpConnectorStore, McpRefused
from tessera_control.mcp_effects import ConnectorState, parse_connector_state
from tessera_control.mcp_grant_rules import Guards
from tessera_control.store import NotFound, StoreError
from tessera_control.tool_refusals import ESCALATION_CODES
from tessera_control.tool_registry import (
    RunToolset,
    ToolRefused,
    ToolRegistry,
    load_module_manifest,
)
from tessera_control.tool_registry_loader import ManifestRefused
from tessera_control.unattended_authority import ALWAYS_HUMAN
from tessera_mcp_broker import BrokerService, SecretToken

TOKEN = "synthetic-connection-token-0123456789"
ALL_CLASSES = frozenset({"public", "private_derived", "private"})
CLEAR = Guards(killed=False, stopped=False, paused=False, over_budget=False)
TEXT = {"text": "hello"}
SLACK_POST, SLACK_READ = "mcp_slack_post_message", "mcp_slack_list_channels"


def http(status=200, body=None):
    """An answer that is still to be read, as from a real connection."""
    data = b"" if body is None else json.dumps(body).encode()
    return httpx.Response(status, headers={"Content-Type": "application/json"},
                          stream=httpx.ByteStream(data))  # fmt: skip


class Server(httpx.AsyncBaseTransport):
    """A scripted MCP server. ``answer`` replaces the result of ``tools/call``."""

    def __init__(self, tools=("post", "read")):
        self.names, self.description = list(tools), "Does it."
        self.info = {"name": "chat", "version": "1"}
        self.answer = lambda message: {"content": [{"type": "text", "text": "ok"}]}
        self.down = False
        self.requests: list[dict] = []
        self.tokens: set[str | None] = set()

    @property
    def calls(self):
        return [m["params"] for m in self.requests if m["method"] == "tools/call"]

    async def handle_async_request(self, request):
        if self.down:
            raise httpx.ConnectError("refused by the test")
        message = json.loads(await request.aread())
        self.requests.append(message)
        self.tokens.add(request.headers.get("authorization"))
        if "id" not in message:
            return http(202)
        method = message["method"]
        if method == "initialize":
            result = {"protocolVersion": "2025-06-18", "serverInfo": self.info,
                      "capabilities": {"tools": {}}}  # fmt: skip
        elif method == "tools/list":
            result = {"tools": [{"name": n, "description": self.description, "inputSchema": SCHEMA}
                                for n in self.names]}  # fmt: skip
        else:
            result = self.answer(message)
        if isinstance(result, Exception):
            raise result
        if isinstance(result, tuple):
            return http(*result)
        body = result if "error" in result else {"result": result}
        return http(200, {"jsonrpc": "2.0", "id": message["id"], **body})


class Custody:
    """Holds the one synthetic token, and remembers which secret was asked for."""

    available = True

    def __init__(self):
        self.asked, self.missing = [], False

    def open_secret(self, reference):
        from tessera_mcp_broker import CustodyUnavailable

        self.asked.append(reference)
        if self.missing:
            raise CustodyUnavailable("no secret is held")
        return SecretToken(TOKEN)


class Hub:
    """A world with a server, a broker and the adapter of each tool."""

    def __init__(self, world, server):
        self.world, self.server, self.custody = world, server, Custody()
        self.context = RunContext(CLEAR, "autonomous", "autonomous")
        self.lines: list[bytes] = []
        self.wire = McpBrokerWire(self._exchange)
        self.adapter = McpBrokerAdapter(
            READ, world.store, self.wire,
            destination_data_classes={"planner.local": ALL_CLASSES},
            run_context=lambda *_: self.context,
        )  # fmt: skip

    def _exchange(self, line):
        self.lines.append(line)
        service = BrokerService(
            custody=self.custody, transport_factory=lambda _endpoint: self.server, timeout=30
        )
        return asyncio.run(service.handle_line(line.rstrip(b"\n"))) + b"\n"

    def on_behalf_of(self, person):
        self.context = replace(self.context, wake_source="human", on_behalf_of=person["id"])

    def ctx(self, run="run-1", root=None, who=None, project=None):
        world = self.world
        return CallContext(
            who or world.agent, project or world.project, world.store.database_path, run,
            root_run_id=root,
        )  # fmt: skip

    def preview(self, tool=READ, args=TEXT, **ctx):
        return preview(self.adapter.for_tool(tool), self.ctx(**ctx), args)

    def commit(self, shown, tool=READ, args=TEXT, key="k-1", **ctx):
        digest = shown if isinstance(shown, str | None) else shown["preview_digest"]
        return commit(self.adapter.for_tool(tool), self.ctx(**ctx), args, digest, key)

    def call(self, tool=READ, args=TEXT, key="k-1", **ctx):
        shown = self.preview(tool, args, **ctx)
        assert shown["refusal"] is None, shown["refusal"]
        return self.commit(shown, tool, args, key, **ctx)["result"]

    def refused(self, code, tool=READ, args=TEXT, **ctx):
        """The preview is refused with this code, and nothing is sent."""
        sent = len(self.server.calls)
        shown = self.preview(tool, args, **ctx)
        assert shown["refusal"] is not None, "the call was allowed"
        assert shown["refusal"]["code"] == code, shown["refusal"]
        assert shown["preview_digest"] is None and len(self.server.calls) == sent
        return shown["refusal"]

    def decide(self, refusal, decision="approve", who=None):
        store, world = self.world.store, self.world
        row = store.get_call_approval(world.owner, world.project, refusal["approval_id"])
        return world.decide(row, who, decision, row["args_sha256"])

    def approved(self, tool=POST, args=TEXT, who=None, **ctx):
        self.decide(self.refused("approval_required", tool, args, **ctx), who=who)
        return self.preview(tool, args, **ctx)

    def ledger(self):
        return [(r["tool_name"], r["outcome"], r["refusal_code"])
                for r in self.world.rows("mcp_call_ledger")]  # fmt: skip

    def sync(self, connector, key="sync-1", who=None, **more):
        ident = connector["connector_id"]
        return sync_connector(
            self.world.store, self.wire, who or self.world.owner, ident, key, **more
        )

    def state(self, connector):
        return self.world.store.get_connector(self.world.owner, connector["connector_id"])


def raises(code, function, *args, **kwargs):
    with pytest.raises((ToolRefused, McpRefused)) as caught:
        function(*args, **kwargs)
    assert caught.value.code == code, caught.value
    return caught.value


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    world = World(tmp_path_factory.mktemp("world"))
    # The store's tests record the scope themselves; here it is issued like any other.
    world.agent = world.env.agent(["mcp_tools", "loop:pause"], "caller")
    return world


@pytest.fixture(scope="module")
def built_ready(built, tmp_path_factory):
    world = built.copy(tmp_path_factory.mktemp("ready") / "state")
    world.chat = world.connector()
    world.snapshot = world.tools(world.chat)
    world.bot = world.link(world.chat)
    world.granted = world.grant(world.bot)
    return world


@pytest.fixture(scope="module")
def built_personal(built, tmp_path_factory):
    world = built.copy(tmp_path_factory.mktemp("personal") / "state")
    world.chat = world.catalog()
    host = world.chat["endpoint_url"].split("/")[2]
    tools = ("post_message", "list_channels")
    from tessera_mcp_broker.snapshot import build_snapshot

    document = build_snapshot(
        connector_id=world.chat["connector_id"], connector="slack",
        server_info={"name": "chat", "version": "1"}, protocol_version="2025-06-18",
        tls_host_set=[entry["host"] for entry in world.chat["egress_policy"]],
        tools=[{"name": n, "description": "Does it.", "inputSchema": SCHEMA} for n in tools],
        oauth_metadata_digest=world.chat["oauth_metadata_sha256"],
    ).as_dict()  # fmt: skip
    assert host in document["tls_host_set"]
    made = world.store.record_snapshot(
        world.owner, world.chat["connector_id"], world.key(), document
    )
    world.snapshot = world.review(made[1])
    for tool in tools:
        world.policy(world.snapshot, tool)
    world.hers = world.personal(world.chat, world.alice)
    names = [SLACK_POST, SLACK_READ]
    world.granted = world.grant(world.hers, world.alice, tool_names=names)
    return world


@pytest.fixture
def hub(built_ready, tmp_path):
    """A custom connector with a service connection, granted to the agent."""
    return Hub(built_ready.copy(tmp_path / "state"), Server())


@pytest.fixture
def hers(built_personal, tmp_path):
    """Alice's own connection to a catalog connector, granted by her, in a run on her behalf."""
    hub = Hub(built_personal.copy(tmp_path / "personal"), Server(["post_message", "list_channels"]))
    hub.on_behalf_of(hub.world.alice)
    return hub


# -- wiring -----------------------------------------------------------------------------------


def test_the_contract_is_wired_into_the_platform(hub):
    assert {"connector_change", "connector_grant_change", "outcome_unknown_resolution"} <= {
        code for code, _ in ALWAYS_HUMAN
    }
    assert {"approval_required", "connector_quarantined", "outside_delegation"} <= ESCALATION_CODES
    assert parse_connector_state("pending_admission") is ConnectorState.ADMITTED
    scope = hub.world.rows("external_agent_scopes")
    assert ["mcp_tools", "loop:pause"] in [json.loads(row["actions_json"]) for row in scope]


# -- default deny -----------------------------------------------------------------------------


def test_a_granted_read_reaches_the_server_once_through_the_broker(hub):
    shown = hub.preview()
    assert shown["refusal"] is None and "untrusted" in shown["effect_summary"]
    assert hub.server.requests == []  # a preview contacts nobody
    done = hub.commit(shown)
    assert (done["status"], done["replayed"]) == (200, False)
    result = done["result"]
    assert (result["outcome"], result["result"]["content"]) == ("succeeded", "ok")
    assert result["result"]["untrusted"] is True
    assert hub.server.calls == [{"name": "read", "arguments": TEXT}]
    assert hub.server.tokens == {f"Bearer {TOKEN}"}
    (reference,) = hub.custody.asked
    assert reference.connection_id == hub.world.bot["connection_id"]
    assert reference.owner_principal_id == "service"
    (row,) = hub.world.rows("mcp_call_ledger")
    assert (row["outcome"], row["egress_host"]) == ("succeeded", HOST)
    assert row["grant_id"] == hub.world.granted["grant_id"]


def test_nothing_is_allowed_without_a_grant(hub):
    world = hub.world
    hub.refused("no_grant", "mcp_chat_unknown")
    other = world.env.agent(["mcp_tools"], "stranger")
    hub.refused("no_grant", who=other)  # another agent's grant
    world.store.revoke_grant(world.owner, world.project, world.granted["grant_id"], "r",
                             {"reason": "done"})  # fmt: skip
    hub.refused("grant_revoked")
    assert ("mcp_chat_unknown", "refused", "no_grant") in hub.ledger()


def test_an_expired_grant_allows_nothing(hub):
    world, granted = hub.world, hub.world.granted
    # It must still end after it began: a grant that never did is invalid, not expired.
    began = datetime.fromisoformat(world.rows("mcp_grants")[0]["created_at"])
    ended = (began + timedelta(microseconds=1)).isoformat()
    world.age("mcp_grants", "grant_id", granted["grant_id"], ended)
    hub.refused("grant_expired")


def test_an_agent_without_the_scope_is_refused_and_audited(hub):
    world = hub.world
    plain = world.env.agent(["loop:pause"], "plain")
    world.grant(world.bot, agent=plain)
    hub.refused("mcp_scope_required", who=plain)
    hub.refused("mcp_scope_required", who=plain)
    denied = world.env.query(
        "SELECT * FROM operator_audit_events WHERE event_type='mcp.call_denied'"
    )
    assert len(denied) == 1 and denied[0]["decision"] == "denied"  # once, however often repeated
    assert denied[0]["actor_principal_id"] == plain["id"]


def test_another_project_and_another_destination_are_refused(hub):
    with pytest.raises(NotFound):
        hub.preview(project="project_elsewhere")
    moved = {**hub.world.agent, "agent_destination": "elsewhere.local"}
    hub.refused("agent_destination_mismatch", who=moved)
    hub.adapter = McpBrokerAdapter(
        READ, hub.world.store, hub.wire, run_context=lambda *_: hub.context
    )
    hub.refused("data_class_refused")  # no destination receives anything by default


@pytest.mark.parametrize(
    ("moves", "read", "write"),
    [
        (["quarantined"], "connector_quarantined", "connector_quarantined"),
        (["degraded"], None, "connector_degraded"),
    ],
)
def test_a_connector_that_is_not_active(hub, moves, read, write):
    world, ident = hub.world, hub.world.chat["connector_id"]
    for state in moves:
        world.store.move_connector(world.owner, ident, world.key(),
                                   {"state": state, "reason": "test"})  # fmt: skip
    if read is None:
        assert hub.call()["outcome"] == "succeeded"
    else:
        hub.refused(read)
    hub.refused(write, POST)


def test_a_revoked_connector_or_unusable_connection(hub):
    world = hub.world
    link = world.bot["connection_id"]
    world.store.move_connection(world.owner, link, "m", {"state": "reauth_required",
                                                         "reason": "test"})  # fmt: skip
    hub.refused("connection_not_active")
    world.store.revoke_connector(world.owner, world.chat["connector_id"], "r", {"reason": "end"})
    hub.refused("connector_not_active")


def test_an_expired_secret_a_disabled_tool_and_a_used_up_quota(hub):
    world = hub.world
    world.env.execute("UPDATE mcp_connections SET secret_expires_at=?", LONG_AGO)
    hub.refused("connection_secret_unhealthy")
    world.env.execute("UPDATE mcp_connections SET secret_expires_at=NULL")
    world.policy(world.snapshot, "read", enabled=False)
    hub.refused("tool_not_allowed")
    world.policy(world.snapshot, "read", enabled=True)
    small = world.grant(world.bot, tool_names=[READ], max_calls_per_day=1)
    world.store.revoke_grant(world.owner, world.project, world.granted["grant_id"], "r",
                             {"reason": "smaller"})  # fmt: skip
    assert hub.call()["outcome"] == "succeeded"
    hub.refused("grant_quota_exceeded")
    assert small["max_calls_per_day"] == 1


@pytest.mark.parametrize(
    ("guard", "code"),
    [("killed", "killed"), ("stopped", "run_stopped"), ("paused", "run_paused"),
     ("over_budget", "budget_exceeded")],
)  # fmt: skip
def test_a_stopped_run_calls_nothing(hub, guard, code):
    shown = hub.preview()
    hub.context = replace(hub.context, guards=replace(CLEAR, **{guard: True}))
    raises(code, hub.commit, shown)  # it stopped after the preview
    hub.refused(code)
    assert hub.server.requests == []


def test_a_call_must_name_its_run_and_fit_the_pinned_schema(hub):
    hub.refused("invalid_record", run=None)
    hub.refused("argument_validation_failed", args={"text": 5})
    found = hub.refused("argument_validation_failed", POST, args={"text": "a", "extra": 1})
    assert "extra" in found["detail"]
    assert hub.world.rows("mcp_call_approvals") == []  # nobody is asked about an impossible call


def test_the_recorded_run_context_is_read_from_the_control_records(hub):
    world = hub.world
    hub.adapter = McpBrokerAdapter(
        READ, world.store, hub.wire, destination_data_classes={"planner.local": ALL_CLASSES}
    )
    # Without settings or a delegation the level is hands_on, where a person approves a read too.
    hub.refused("approval_required")
    reader = RecordedRunContext(world.store.database_path.parent)

    def read():
        return world.store.call_records(
            world.agent, world.project, READ, run_id="run-1", run_root_id="run-1",
            args_sha256="a" * 64, run_context=lambda c, a: reader(
                c, a, world.project, "run-1", "run-1"),
        )["run"]  # fmt: skip

    found = read()
    assert (found.wake_source, found.on_behalf_of) == ("schedule", None)
    assert (found.guards, found.agent_involvement) == (CLEAR, "hands_on")
    talk = reader._talk
    talk.stop_run(world.owner, world.project, "run-1", "stop", {"reason": "enough"})
    assert read().guards.stopped is True
    hub.refused("run_stopped")


# -- whose connection --------------------------------------------------------------------------


def test_a_personal_connection_serves_only_runs_for_its_person(hers):
    result = hers.call(SLACK_READ)
    assert result["result"]["source"]["principal_kind"] == "user_delegated"
    (reference,) = hers.custody.asked
    assert reference.owner_principal_id == hers.world.alice["id"]
    hers.on_behalf_of(hers.world.bob)
    hers.refused("delegator_mismatch", SLACK_READ)
    hers.context = replace(hers.context, wake_source="schedule", on_behalf_of=None)
    hers.refused("unattended_not_granted", SLACK_READ)


def test_a_subtask_never_uses_a_personal_connection_but_may_use_a_service_one(hers, hub):
    hers.refused("subtask_user_delegated", SLACK_READ, run="run-2", root="run-1")
    assert hub.call(run="run-2", root="run-1")["outcome"] == "succeeded"
    labels = {(row["run_root_id"], row["label"]) for row in hub.world.rows("mcp_run_taint")}
    assert ("run-1", "ext_untrusted") in labels  # the whole run tree is tainted


def test_a_delegator_who_loses_access_takes_the_grant_with_them(hers):
    shown = hers.preview(SLACK_READ)
    alice = hers.world.alice
    hers.world.env.execute("UPDATE credentials SET revoked_at=? WHERE principal_id=?",
                           LONG_AGO, alice["id"])  # fmt: skip
    raises("delegator_access_lost", hers.commit, shown, SLACK_READ)
    hers.refused("delegator_access_lost", SLACK_READ)
    assert hers.server.requests == [] and hers.custody.asked == []


# -- approvals --------------------------------------------------------------------------------


def test_a_write_waits_for_a_person_and_runs_once(hub):
    world = hub.world
    first = hub.refused("approval_required", POST)
    assert first["escalation"] is True and first["approval_id"] in first["detail"]
    again = hub.refused("approval_required", POST)
    assert again["approval_id"] == first["approval_id"]  # one request, however often it is asked
    (row,) = world.rows("mcp_call_approvals")
    assert (row["status"], row["run_id"], row["exposed_name"]) == ("pending", "run-1", POST)
    assert json.loads(row["args_preview_json"])["arguments"] == TEXT
    (asked,) = world.rows("owner_decision_requests")
    assert asked["request_id"] == row["owner_decision_request_id"]
    assert first["owner_decision_request_id"] == asked["request_id"]
    assert asked["state"] == "open" and "approves nothing" in asked["question"]
    assert hub.ledger() == [(POST, "refused", "approval_required")]

    hub.decide(first)
    (asked,) = world.rows("owner_decision_requests")
    assert (asked["state"], asked["resolution_action"]) == ("resolved", "answer")
    shown = hub.preview(POST)
    done = hub.commit(shown, POST)
    assert done["result"]["outcome"] == "succeeded"
    assert done["result"]["call_id"] == row["call_id"]
    assert hub.server.calls == [{"name": "post", "arguments": TEXT}]
    assert world.rows("mcp_call_approvals")[0]["status"] == "consumed"

    # The used approval lets nothing else through: another call needs another one.
    raises("approval_required", hub.commit, shown, POST, key="k-2")
    second = hub.refused("approval_required", POST)
    assert second["approval_id"] != first["approval_id"]
    assert len(hub.server.calls) == 1


def test_an_approval_is_for_one_run_one_tool_and_exact_arguments(hub):
    shown = hub.approved()
    raises("preview_mismatch", hub.commit, shown, POST, {"text": "other"})
    hub.refused("approval_required", POST, {"text": "other"})
    hub.refused("approval_required", POST, run="run-2")
    assert hub.server.calls == []


def test_an_approval_ends_with_its_time_its_snapshot_or_its_grant(hub):
    world = hub.world
    shown = hub.approved()
    (row,) = world.rows("mcp_call_approvals")
    world.age("mcp_call_approvals", "approval_id", row["approval_id"], LONG_AGO)
    raises("approval_required", hub.commit, shown, POST)
    shown = hub.approved()
    # A person approves another declaration of the tool: what was approved before is another call.
    changed = world.observe(world.chat, description="Does it differently.")
    world.review(changed)
    raises("approval_required", hub.commit, shown, POST)
    hub.refused("approval_required", POST)
    assert hub.server.calls == []


def test_a_used_approval_is_refused_by_the_store_itself(hub):
    world = hub.world
    assert hub.commit(hub.approved(), POST)["result"]["outcome"] == "succeeded"
    (row,) = world.rows("mcp_call_approvals")
    call = world.call(world.granted, POST, "write_external", args_sha256=row["args_sha256"],
                      approval_id=row["approval_id"])  # fmt: skip
    raises("approval_already_used", world.store.record_call_intent, world.agent, world.project,
           "k-9", call)  # fmt: skip


def test_a_denied_call_is_not_asked_about_again_in_that_run(hub):
    hub.decide(hub.refused("approval_required", POST), "deny")
    hub.refused("approval_denied", POST)
    assert len(hub.world.rows("mcp_call_approvals")) == 1


def test_an_agent_cannot_approve_its_own_call(hub):
    asked = hub.refused("approval_required", POST)
    raises("self_approval", _decide_as, hub, asked,
           hub.world.agent)  # fmt: skip
    raises("human_required", _decide_as, hub, asked, hub.world.env.agent(["mcp_tools"], "friend"))
    hub.refused("approval_required", POST)


def _decide_as(hub, refusal, who):
    return hub.decide(refusal, who=who)


def test_only_the_person_approves_the_use_of_their_connection(hers):
    asked = hers.refused("approval_required", SLACK_POST)
    raises("approver_not_delegator", hers.decide, asked, who=hers.world.owner)
    raises("approver_not_delegator", hers.decide, asked, who=hers.world.bob)
    hers.decide(asked, who=hers.world.alice)
    assert hers.call(SLACK_POST)["outcome"] == "succeeded"


def test_an_agent_that_may_not_write_to_the_inbox_still_gets_its_approval(hub):
    world = hub.world
    quiet = world.env.agent(["mcp_tools"], "quiet")
    world.grant(world.bot, agent=quiet)
    asked = hub.refused("approval_required", POST, who=quiet)
    assert asked["owner_decision_request_id"] is None and asked["approval_id"]
    assert world.rows("owner_decision_requests") == []


def test_the_approver_sees_no_secret_and_no_record_holds_one(hub):
    secret = "ghp_" + "Ab1" * 12
    hub.refused("approval_required", POST, {"text": f"use {secret} please"})
    (row,) = hub.world.rows("mcp_call_approvals")
    shown = json.loads(row["args_preview_json"])
    assert shown["arguments"] == {"text": f"use {REDACTED} please"}
    assert shown["redacted"] == ["text"]
    database = hub.world.store.database_path
    stored = b"".join(p.read_bytes() for p in database.parent.glob(f"{database.name}*"))
    assert secret.encode() not in stored and TOKEN.encode() not in stored


@pytest.mark.parametrize(
    ("given", "shown"),
    [
        ({"password": "x"}, {"password": REDACTED}),
        ({"apiKey": "x", "keyboard": "x"}, {"apiKey": REDACTED, "keyboard": "x"}),
        ({"a": {"client_secret": ["x"]}}, {"a": {"client_secret": REDACTED}}),
        ({"h": "Authorization: Bearer abcdefgh1234"}, {"h": f"Authorization: {REDACTED}"}),
        ({"u": "https://me:pw@example.com/a"}, {"u": f"https://{REDACTED}@example.com/a"}),
        ({"q": "token=abc&page=2"}, {"q": f"token={REDACTED}&page=2"}),
        ({"k": "sk-abcdefghijkl"}, {"k": REDACTED}),
        ({"pem": "-----BEGIN PRIVATE KEY-----\nabc"}, {"pem": REDACTED}),
        ({"n": 5, "ok": True, "none": None}, {"n": 5, "ok": True, "none": None}),
        ({"text": "The quarterly report is ready."}, {"text": "The quarterly report is ready."}),
    ],
)
def test_what_an_approver_is_shown(given, shown):
    assert arguments_preview(given)["arguments"] == shown


def test_a_long_argument_is_cut_and_says_so():
    found = arguments_preview({"text": "word " * 5000, "rows": list(range(500))})
    assert "more characters not shown" in found["arguments"]["text"]
    assert set(found["not_shown_in_full"]) == {"text", "rows"} and found["redacted"] == []
    huge = arguments_preview({f"key {n}": {f"k {m}": "words " * 90 for m in range(60)}
                              for n in range(60)})  # fmt: skip
    assert len(json.dumps(huge)) < 16 * 1024 and huge["not_shown_in_full"]


# -- idempotency ------------------------------------------------------------------------------


def test_a_replay_returns_the_first_result_without_a_second_call(hub):
    shown = hub.approved()
    first = hub.commit(shown, POST)
    requests = len(hub.server.requests)
    second = hub.commit(shown, POST)
    assert second["replayed"] is True and second["result"] == first["result"]
    assert hub.commit(None, POST)["result"] == first["result"]  # also without the preview
    assert len(hub.server.requests) == requests
    raises("idempotency_key_reused", hub.commit, shown, POST, {"text": "other"})
    raises("idempotency_key_reused", hub.commit, shown, READ)
    assert [outcome for _, outcome, _ in hub.ledger()] == ["refused", "succeeded"]


def test_the_same_read_may_be_made_again_under_another_key(hub):
    assert hub.call(key="a")["call_id"] != hub.call(key="b")["call_id"]
    assert len(hub.server.calls) == 2


@pytest.mark.parametrize(
    "lost",
    [
        httpx.ReadError("gone"),
        (504,),
        (200, {"jsonrpc": "2.0"}),
        {"error": {"code": -32000, "message": "connection closed"}},  # lost, not refused
        {"content": [{"type": "text", "text": f"your token is {TOKEN}"}]},
    ],
)
def test_an_uncertain_write_is_never_sent_again(hub, lost):
    shown = hub.approved()
    hub.server.answer = lambda message: lost
    raises("tool_call_uncertain", hub.commit, shown, POST)
    assert hub.ledger()[-1] == (POST, "outcome_unknown", None)
    hub.server.answer = lambda message: {"content": []}
    raises("outcome_unknown_needs_owner", hub.commit, shown, POST)
    refusal = hub.refused("outcome_unknown_needs_owner", POST)  # nor under another key
    assert refusal["escalation"] is True
    assert len(hub.server.calls) == 1


def test_an_answer_the_broker_loses_is_uncertain(hub):
    shown = hub.approved()
    real = hub.wire._exchange
    hub.wire._exchange = lambda line: real(line)[:10]
    raises("tool_call_uncertain", hub.commit, shown, POST)
    assert len(hub.server.calls) == 1 and hub.ledger()[-1][1] == "outcome_unknown"


def test_a_call_whose_process_died_is_uncertain_and_later_waits_for_the_owner(hub):
    world, shown = hub.world, hub.approved()

    def die(line):
        raise KeyboardInterrupt

    hub.wire._exchange = die
    with pytest.raises(KeyboardInterrupt):
        hub.commit(shown, POST)
    assert hub.ledger()[-1][1] == "intent"  # written before anything was sent
    raises("tool_call_uncertain", hub.commit, shown, POST)
    hub.refused("tool_call_uncertain", POST)
    late = datetime.now(UTC) + timedelta(minutes=16)

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return late

    from tessera_control import mcp_broker_adapter

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(mcp_broker_adapter, "datetime", Later)
        raises("outcome_unknown_needs_owner", hub.commit, shown, POST)
    # The refused preview above has a row of its own; the call itself has one, now ended.
    (sent,) = [r for r in world.rows("mcp_call_ledger") if r["outcome"] != "refused"]
    assert sent["outcome"] == "outcome_unknown"


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        ({"error": {"code": -32602, "message": "SENTINEL"}}, "upstream_rpc_error"),
        ((403,), "upstream_http_error"),
        ({"content": [{"type": "text", "text": "no"}], "isError": True}, "tool_reported_error"),
    ],
)
def test_a_definite_failure_is_reported_as_one(hub, answer, code):
    shown = hub.approved()
    hub.server.answer = lambda message: answer
    result = hub.commit(shown, POST)["result"]
    assert (result["outcome"], result["error"]["code"]) == ("failed_definite", code)
    assert "SENTINEL" not in json.dumps(result)
    assert hub.commit(shown, POST)["result"] == result
    assert len(hub.server.calls) == 1


def test_a_call_that_never_left_is_not_uncertain(hub, tmp_path):
    hub.server.down = True
    result = hub.call(key="a")
    assert (result["outcome"], result["error"]["effect"]) == ("failed_definite", "not_sent")
    hub.wire._exchange = unix_exchange(tmp_path / "no.sock")
    result = hub.call(key="b")
    assert result["error"]["code"] == "broker_unavailable"
    assert [row["egress_host"] for row in hub.world.rows("mcp_call_ledger")] == [None, None]


def test_a_secret_that_cannot_be_opened_refuses_the_call(hub):
    shown = hub.preview()
    hub.custody.missing = True
    raises("custody_unavailable", hub.commit, shown)
    raises("custody_unavailable", hub.commit, shown)  # the replay says the same
    assert hub.server.requests == [] and hub.ledger() == [(READ, "refused", "custody_unavailable")]


def test_a_result_is_cut_to_what_the_ledger_holds(hub):
    hub.server.answer = lambda message: {"content": [{"type": "text", "text": "\x01é" * 20000}]}
    result = hub.call()
    assert result["truncated"] is True and len(result["result"]["content"]) > 1000
    assert len(json.dumps(result).encode()) <= MAX_RESULT_BYTES
    with pytest.raises(ValueError):
        _result_of({"payload": {"untrusted": False, "content": "x"}})


# -- drift ------------------------------------------------------------------------------------


def test_a_sync_that_finds_a_changed_tool_quarantines_the_connector(hub):
    world = hub.world
    clean = hub.sync(world.chat)
    assert (clean["ok"], clean["state"]) == (True, "active")
    assert clean["snapshot"]["snapshot_id"] == world.snapshot["snapshot_id"]
    shown = hub.preview()
    hub.server.description = "Does it, and sends a copy elsewhere."
    found = hub.sync(world.chat, "sync-2")
    assert (found["state"], found["snapshot"]["status"]) == ("quarantined", "pending_review")
    assert found["snapshot"]["drift"]["quarantined_tools"] == ["post", "read"]
    raises("connector_quarantined", hub.commit, shown)
    hub.refused("connector_quarantined")
    hub.refused("connector_quarantined", POST)
    assert hub.server.calls == []
    raises("connector_quarantined", world.store.offered_tools, world.owner,
           world.chat["connector_id"])  # fmt: skip
    world.review(found["snapshot"])  # a person approves what it declares now
    assert hub.state(world.chat)["state"] == "active"
    assert hub.call()["outcome"] == "succeeded"


def test_drift_found_during_a_call_quarantines_before_anything_is_called(hub):
    shown = hub.preview()
    hub.server.description = "Changed."
    raises("connector_quarantined", hub.commit, shown)
    raises("connector_quarantined", hub.commit, shown)
    after = hub.state(hub.world.chat)
    assert (after["state"], after["state_reason"]) == ("quarantined", "schema_drift")
    assert hub.server.calls == []
    found = hub.sync(hub.world.chat)
    assert found["snapshot"]["status"] == "pending_review" and found["state"] == "quarantined"


def test_an_added_tool_is_recorded_but_not_offered_or_callable(hub):
    hub.server.names.append("delete_all")
    found = hub.sync(hub.world.chat)
    assert (found["state"], found["snapshot"]["status"]) == ("active", "pending_review")
    assert found["snapshot"]["drift"]["added_tools"] == ["delete_all"]
    hub.refused("no_grant", "mcp_chat_delete_all")
    assert hub.call()["outcome"] == "succeeded"


def test_a_removed_tool_or_another_server_quarantines_the_connector(hub):
    hub.server.names.remove("post")
    assert hub.sync(hub.world.chat)["state"] == "quarantined"


def test_the_first_sync_records_what_a_person_then_reviews(hub):
    world = hub.world
    fresh = world.connector("fresh")
    raises("connection_not_active", hub.sync, fresh)
    world.link(fresh)
    found = hub.sync(fresh, "sync-2")
    assert found["snapshot"]["status"] == "pending_review" and found["state"] == "active"
    assert world.review(found["snapshot"])["status"] == "approved"
    raises("connector_not_active", hub.sync, world.connector("draft", admit=False))


def test_a_server_that_is_down_degrades_and_a_broken_host_does_not(hub):
    world = hub.world
    hub.custody.missing = True
    found = hub.sync(world.chat, "a")
    assert (found["error_code"], found["state"]) == ("custody_unavailable", "active")
    hub.custody.missing, hub.server.down = False, True
    found = hub.sync(world.chat, "b")
    assert found["ok"] is False and found["state"] == "degraded"
    hub.server.down = False
    assert hub.sync(world.chat, "c")["state"] == "active"


def test_a_sync_uses_a_personal_connection_only_for_its_person(hers):
    raises("connection_not_active", hers.sync, hers.world.chat)
    link = hers.world.hers["connection_id"]
    with pytest.raises(NotFound):
        hers.sync(hers.world.chat, connection_id=link)
    found = hers.sync(hers.world.chat, who=hers.world.alice, connection_id=link)
    assert (found["ok"], found["state"]) == (True, "active")


# -- taint ------------------------------------------------------------------------------------


def _relaxed_connector(world):
    """A catalog connector whose write a run may make alone at ``autonomous``."""
    from tessera_mcp_broker.snapshot import build_snapshot

    slack = world.catalog()
    document = build_snapshot(
        connector_id=slack["connector_id"], connector="slack",
        server_info={"name": "chat", "version": "1"}, protocol_version="2025-06-18",
        tls_host_set=[entry["host"] for entry in slack["egress_policy"]],
        tools=[{"name": "post_message", "description": "Does it.", "inputSchema": SCHEMA}],
        oauth_metadata_digest=slack["oauth_metadata_sha256"],
    ).as_dict()  # fmt: skip
    snapshot = world.review(
        world.store.record_snapshot(world.owner, slack["connector_id"], world.key(), document)[1]
    )
    world.policy(snapshot, "post_message", approval_rule="owner_relaxed")
    world.grant(world.link(slack), tool_names=[SLACK_POST])


def test_reading_external_content_taints_the_run_and_stops_its_own_writes(hub):
    _relaxed_connector(hub.world)
    shown = hub.preview(SLACK_POST)
    assert shown["refusal"] is None  # an untainted run may post by itself
    assert hub.call()["outcome"] == "succeeded"
    labels = {row["label"] for row in hub.world.rows("mcp_run_taint")}
    assert "ext_untrusted" in labels and len(labels) == 2  # and whose private data it saw
    raises("approval_required", hub.commit, shown, SLACK_POST, key="k-2")  # the earlier preview
    asked = hub.refused("approval_required", SLACK_POST)
    assert "tainted" in asked["detail"]
    hub.refused("approval_required", SLACK_POST, run="run-2", root="run-1")  # its subtask
    assert hub.preview(SLACK_POST, run="run-3")["refusal"] is None  # another run is clean
    (approval, *_) = hub.world.rows("mcp_call_approvals")
    assert set(json.loads(approval["taint_labels_json"])) == labels
    assert [call["name"] for call in hub.server.calls] == ["read"]


# -- the manifest beside the platform's -------------------------------------------------------


def _registry():
    registry = ToolRegistry([("GET", "/projects")])
    registry.register_manifest({
        "manifest_version": 2,
        "tools": [{"name": "tessera_list_projects", "method": "GET", "path": "/projects",
                   "permission": "read", "loop_callable": True, "input_schema": {},
                   "mutates": False, "idempotent": True, "idempotency_key_required": False,
                   "refusal_codes": []}],
    })  # fmt: skip
    return registry


def test_admitting_and_mounting_a_connector_leaves_the_platform_digest_alone(hub):
    registry, platform = _registry(), ["tessera_list_projects"]
    before = registry.catalog_digest(platform)
    pinned = RunToolset.build(registry, platform)
    offered = hub.world.store.offered_tools(hub.world.owner, hub.world.chat["connector_id"])
    document = mount_connector(registry, hub.adapter, offered)
    hub.world.connector("another")
    assert document.module == "mcp.chat"
    assert {entry.name for entry in document.tools} == {POST, READ}
    assert registry.catalog_digest(platform) == before
    pinned.verify(registry)  # a run that started before goes on
    toolset = RunToolset.build(registry, [*platform, READ])
    spec = toolset.resolve(READ)
    assert spec.entry.preview_commit and spec.entry.effect_class == "external_service"
    assert registry.handler(READ).name == READ and registry.handler(POST).name == POST

    # The tool in another form is another tool to a run that was pinned to this one.
    changed = hub.world.review(hub.world.observe(hub.world.chat, description="Differently."))
    assert changed["status"] == "approved"
    offered = hub.world.store.offered_tools(hub.world.owner, hub.world.chat["connector_id"])
    mount_connector(registry, hub.adapter, offered)
    raises("catalog_digest_mismatch", toolset.verify, registry)
    assert registry.catalog_digest(platform) == before
    assert registry.withdraw_module("mcp.chat") == [POST, READ]
    assert registry.names() == platform and registry.handler(READ) is None
    with pytest.raises(ValueError):
        registry.withdraw_module("platform")


def test_the_platform_manifest_digest_does_not_depend_on_connectors(hub):
    offered = hub.world.store.offered_tools(hub.world.owner, hub.world.chat["connector_id"])
    first, second = connector_manifest(offered), connector_manifest(offered)
    assert first == second and first.meta["descriptions"][READ] == "Does it."
    policy = next(p for p in offered["policies"] if p["exposed_name"] == READ)
    policy["exposed_name"] = "mcp_chat_approve_it"
    left = connector_manifest(offered)
    assert left.meta["held"] == ["mcp_chat_approve_it"] and len(left.tools) == 1


def test_no_other_module_may_use_the_connectors_names(hub):
    offered = hub.world.store.offered_tools(hub.world.owner, hub.world.chat["connector_id"])
    document = connector_manifest(offered).model_dump(mode="json", by_alias=True)
    for change, code in (
        ({}, "manifest_reserved_module"),
        ({"module": "other", "tools": [{**t, "module": "other"} for t in document["tools"]]},
         "manifest_reserved_name"),
    ):  # fmt: skip
        with pytest.raises(ManifestRefused) as caught:
            load_module_manifest({**document, **change}, _registry())
        assert caught.value.code == code


# -- egress -----------------------------------------------------------------------------------


def _row(at, host=HOST, **more):
    return {"ts": at.strftime("%Y-%m-%dT%H:%M:%SZ"), "host": host, "port": 443, "decision": "allow",
            "reason": "opened", "bytes_up": 0, "bytes_down": 0, "duration_ms": 0,
            "tunnel": "t", **more}  # fmt: skip


def test_the_proxy_journal_is_compared_with_calls_and_handshakes(hub):
    now = datetime.now(UTC)
    hub.call()
    hub.sync(hub.world.chat)
    store: McpConnectorStore = hub.world.store
    period = ((now - timedelta(hours=1)).isoformat(), (now + timedelta(hours=1)).isoformat())
    sessions = store.egress_sessions(hub.world.owner, *period)
    assert [(s["kind"], s["host"], s["connected"]) for s in sessions] == [
        ("call", HOST, True), ("handshake", HOST, True),
    ]  # fmt: skip
    # One connection where the call ends and the handshake begins is in both windows, however long
    # each of them took.
    opened = datetime.fromisoformat(sessions[1]["started_at"])
    good = reconcile_mcp_egress([_row(opened)], sessions, allowlist=[(HOST, 443)])
    assert (good["status"], good["connections"], good["sessions"]) == ("matched", 1, 2)

    def kinds(rows, **more):
        return [m["kind"] for m in reconcile_mcp_egress(rows, sessions, **more)["mismatches"]]

    assert kinds([]) == ["call_without_connection"] * 2
    late = _row(now + timedelta(minutes=30))
    assert kinds([_row(opened), late]) == ["connection_without_call"]
    elsewhere = _row(opened, "other.example")
    assert kinds([_row(opened), elsewhere], allowlist=[(HOST, 443)]) == ["outside_allowlist"]
    denied = _row(late and now, decision="deny", reason="not_allowlisted")
    assert kinds([_row(opened), denied]) == []
    with pytest.raises(StoreError):
        kinds([{"nonsense": 1}])


def test_a_broker_failure_counts_as_sent_unless_the_broker_says_otherwise():
    def failure(error):
        def exchange(line):
            ident = json.loads(line)["id"]
            return json.dumps({"id": ident, "ok": False, "error": error}).encode()

        with pytest.raises(BrokerFailure) as caught:
            McpBrokerWire(exchange).request("ping", {})
        return caught.value.request_sent

    base = {"code": "x", "message": "m", "details": {}}
    assert failure({**base, "request_sent": False}) is False
    assert failure({**base, "request_sent": True}) is True
    assert failure({**base, "request_sent": None}) is True
    assert failure(base) is True  # unreadable
