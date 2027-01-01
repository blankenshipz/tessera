"""The MCP connector hub's store: tenancy, admission, drift, grants, sign-ins, approvals, the
call ledger and taint. Synthetic state; no network, provider or secret."""

from __future__ import annotations

import copy
import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from campaign_fixture import Env

from tessera_control import mcp_connector_store
from tessera_control.mcp_connector_store import McpConnectorStore, McpRefused
from tessera_control.mcp_grant_rules import grant_terms_problem
from tessera_control.store import Forbidden, NotFound, Store, StoreError, canonical_digest
from tessera_mcp_broker.snapshot import build_snapshot

SHA, ARGS, OTHER = "a" * 64, "b" * 64, "c" * 64
SCHEMA = {"type": "object", "properties": {"text": {"type": "string"}}}
HOST = "mcp.chat.example"
STATE = "synthetic-state-" + "x" * 32
NONCE = "n" * 43
SECRET = {"secret_version": 1, "kek_id": "kek-1", "secret_blob_sha256": SHA}
POST, READ = "mcp_chat_post", "mcp_chat_read"


def _in(**delta):
    return (datetime.now(UTC) + timedelta(**delta)).isoformat()


class World:
    """An owner, two enrolled people, an agent with ``mcp_tools`` and a store."""

    def __init__(self, tmp_path):
        self.env = Env(tmp_path)
        self.store = McpConnectorStore(self.env.state)
        self.owner, self.project = self.env.owner, self.env.project["id"]
        self.alice, self.bob = self.env.human("alice"), self.env.human("bob")
        self.agent = self._enrol("agent")
        self.count = 0

    def _enrol(self, name):
        """No API issues the ``mcp_tools`` scope yet, so the test records it."""
        agent = self.env.agent(None, name)
        self.env.execute(
            "INSERT INTO external_agent_scopes VALUES (?, ?, ?)",
            agent["credential_id"], '["mcp_tools"]', "planner.local",
        )  # fmt: skip
        agent["agent_destination"] = "planner.local"
        return agent

    def copy(self, path):
        """The same world on its own copy of the state, so that it is built only once."""
        shutil.copytree(self.env.state, path)
        twin = copy.copy(self)
        twin.env = copy.copy(self.env)
        twin.env.state, twin.env._actors = path, dict(self.env._actors)
        twin.env.plain, twin.store = Store(path), McpConnectorStore(path)
        return twin

    def key(self):
        self.count += 1
        return f"key-{self.count}"

    # -- connectors and tools
    def connector(self, slug="chat", auth="static_token", admit=True):
        body = {"kind": "custom", "auth_mode": auth, "slug": slug, "display_name": "Chat",
                "endpoint_url": f"https://{HOST}/mcp", "egress_hosts": [f"{HOST}:443"]}  # fmt: skip
        if auth == "oauth_pkce":
            names = ("metadata_url", "authorization_url", "token_url", "revocation_url")
            body["oauth_metadata"] = {name: f"https://{HOST}/{name}" for name in names}
        made = self.store.create_connector(self.owner, self.key(), body)[1]
        return self.admit(made) if admit else made

    def catalog(self, key="slack"):
        body = {"kind": "catalog", "catalog_key": key, "auth_mode": "static_token"}
        return self.admit(self.store.create_connector(self.owner, self.key(), body)[1])

    def admit(self, made, who=None):
        body = {"expected_row_version": made["row_version"],
                "admission_digest": made["current_admission_digest"]}  # fmt: skip
        ident = made["connector_id"]
        return self.store.admit_connector(who or self.owner, ident, self.key(), body)[1]

    def document(self, connector, tools=("post", "read"), description="Does it.", **server):
        return build_snapshot(
            connector_id=connector["connector_id"],
            connector=connector["slug"],
            server_info={"name": "chat", "version": "1", **server},
            protocol_version="2025-06-18",
            tls_host_set=[entry["host"] for entry in connector["egress_policy"]],
            tools=[{"name": n, "description": description, "inputSchema": SCHEMA} for n in tools],
        ).as_dict()

    def observe(self, connector, who=None, **changes):
        return self.store.record_snapshot(
            who or self.owner, connector["connector_id"], self.key(),
            self.document(connector, **changes),
        )[1]  # fmt: skip

    def review(self, snapshot, decision="approve", who=None, digest=None):
        expected = digest or snapshot["upstream_catalog_sha256"]
        body = {"decision": decision, "expected_catalog_sha256": expected}
        return self.store.review_snapshot(
            who or self.owner, snapshot["connector_id"], snapshot["snapshot_id"], self.key(), body
        )[1]

    def policy(self, snapshot, tool, effect=None, confirm=True, **more):
        body = {"snapshot_id": snapshot["snapshot_id"], "upstream_name": tool,
                "confirm_loosening": confirm, **more}  # fmt: skip
        if effect is not None:
            body["effect_class"] = effect
        return self.store.set_tool_policy(
            self.owner, snapshot["connector_id"], self.key(), body
        )[1]  # fmt: skip

    def tools(self, connector):
        snapshot = self.review(self.observe(connector))
        self.policy(snapshot, "post", "write_external")
        self.policy(snapshot, "read", "read_only")
        return snapshot

    def policies(self, connector):
        listed = self.store.list_tool_policies(self.owner, connector["connector_id"])
        return {row["upstream_name"]: row for row in listed["tool_policies"]}

    # -- connections, grants and calls
    def link(self, connector, who=None, kind="service_account", confirm=True):
        who = who or self.owner
        body = {"connector_id": connector["connector_id"], "principal_kind": kind,
                "external_account_label": "bot@chat", "secret": SECRET}  # fmt: skip
        made = self.store.create_connection(who, self.key(), body)[1]
        if not confirm:
            return made
        return self.store.confirm_connection(
            who, made["connection_id"], self.key(), {"expected_account_label": "bot@chat"}
        )[1]

    def personal(self, connector, who):
        """A personal connection needs a catalog connector."""
        return self.link(connector, who, "user_delegated")

    def grant(self, link, who=None, agent=None, **changes):
        body = {"agent_principal_id": (agent or self.agent)["id"],
                "connection_id": link["connection_id"], "tool_names": [POST, READ],
                "max_effect_class": "write_external", "max_calls_per_day": 10,
                "expires_at": _in(days=7), **changes}  # fmt: skip
        return self.store.create_grant(who or self.owner, self.project, self.key(), body)[1]

    def pin(self, name):
        row = self.env.query("SELECT * FROM mcp_tool_policies WHERE exposed_name=?", name)[0]
        return {"snapshot_id": row["snapshot_id"], "tool_sha256": row["tool_sha256"]}

    def call(self, grant, tool=READ, effect="read_only", **changes):
        return {"run_id": "run-1", "run_root_id": "run-1", "grant_id": grant["grant_id"],
                "exposed_name": tool, "args_sha256": ARGS, "effect_class": effect,
                **self.pin(tool), **changes}  # fmt: skip

    def intent(self, call, key="call-1", who=None):
        return self.store.record_call_intent(who or self.agent, self.project, key, call)[1]

    def ask(self, grant, tool=POST, effect="write_external", **changes):
        body = {"run_id": "run-1", "run_root_id": "run-1", "grant_id": grant["grant_id"],
                "exposed_name": tool, "args_sha256": ARGS, "args_preview": {"text": "hi"},
                "effect_class": effect, "expires_at": _in(hours=1), **changes}  # fmt: skip
        return self.store.request_call_approval(self.agent, self.project, self.key(), body)[1]

    def decide(self, approval, who=None, decision="approve", digest=ARGS):
        body = {"decision": decision, "expected_args_sha256": digest}
        return self.store.decide_call_approval(
            who or self.owner, self.project, approval["approval_id"], self.key(), body
        )[1]

    def complete(self, call_id, outcome="succeeded", who=None, **more):
        body = {"outcome": outcome, **more}
        return self.store.complete_call(who or self.agent, self.project, call_id, body)[1]

    def rows(self, table):
        return self.env.query(f"SELECT * FROM {table}")

    def events(self):
        return [r["event_type"] for r in self.env.query(
            "SELECT event_type FROM events WHERE event_type LIKE 'mcp.%' ORDER BY cursor"
        )]  # fmt: skip

    def age(self, table, column, ident, value):
        """Move an expiry into the past. The triggers forbid it, so they are set aside."""
        names = {"mcp_grants": "mcp_grants_terms_fixed", "mcp_oauth_flows": "mcp_oauth_flows_fixed",
                 "mcp_call_approvals": "mcp_call_approvals_single_use"}  # fmt: skip
        sql = self.env.query("SELECT sql FROM sqlite_schema WHERE name=?", names[table])[0][0]
        self.env.execute(f"DROP TRIGGER {names[table]}")
        self.env.execute(f"UPDATE {table} SET expires_at=? WHERE {column}=?", value, ident)
        self.env.execute(sql)


LONG_AGO = "2026-01-01T00:00:00.000000Z"


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    return World(tmp_path_factory.mktemp("world"))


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
    tools = ("post_message", "list_channels")
    world.snapshot = world.review(world.observe(world.chat, tools=tools))
    for tool in tools:
        world.policy(world.snapshot, tool)
    world.hers = world.personal(world.chat, world.alice)
    names = ["mcp_slack_post_message", "mcp_slack_list_channels"]
    world.granted = world.grant(world.hers, world.alice, tool_names=names)
    return world


@pytest.fixture
def world(built, tmp_path):
    return built.copy(tmp_path / "state")


@pytest.fixture
def ready(built_ready, tmp_path):
    """A custom connector with two tools, a service connection and a grant."""
    return built_ready.copy(tmp_path / "state")


@pytest.fixture
def personal(built_personal, tmp_path):
    """Alice's own connection to a catalog connector, and her grant."""
    return built_personal.copy(tmp_path / "state")


def refused(code, function, *args, **kwargs):
    with pytest.raises(McpRefused) as caught:
        function(*args, **kwargs)
    assert caught.value.code == code, caught.value
    return caught.value


# -- connectors -------------------------------------------------------------------------------


def test_a_connector_is_registered_read_changed_and_listed(world):
    made = world.connector(admit=False)
    ident = made["connector_id"]
    assert (made["state"], made["row_version"], made["admission_digest"]) == ("draft", 1, None)
    assert made["egress_policy"] == [{"host": HOST, "port": 443}] and "org_id" not in made
    assert world.store.get_connector(world.alice, ident) == made
    change = {"expected_row_version": 1, "display_name": "Talk"}
    changed = world.store.update_connector(world.owner, ident, world.key(), change)[1]
    assert (changed["display_name"], changed["row_version"]) == ("Talk", 2)
    assert changed["endpoint_url"] == made["endpoint_url"]
    refused("mcp_revision_conflict", world.store.update_connector, world.owner, ident,
            world.key(), change)  # fmt: skip
    refused("mcp_name_taken", world.connector)
    for slug in ("two", "three"):
        world.connector(slug)
    first = world.store.list_connectors(world.owner, limit=2)
    rest = world.store.list_connectors(world.owner, limit=2, cursor=first["next_cursor"])
    slugs = [row["slug"] for row in first["connectors"] + rest["connectors"]]
    assert slugs == ["three", "two", "chat"] and rest["next_cursor"] is None
    drafts = world.store.list_connectors(world.owner, state="draft")["connectors"]
    assert [row["slug"] for row in drafts] == ["chat"]
    with pytest.raises(StoreError, match="cursor"):
        world.store.list_connectors(world.owner, cursor="???")


@pytest.mark.parametrize(
    "change",
    [
        {"endpoint_url": f"http://{HOST}/"},
        {"endpoint_url": "https://127.0.0.1/", "egress_hosts": ["127.0.0.1:443"]},
        {"endpoint_url": f"https://{HOST}:8443/"},
        {"endpoint_url": "https://elsewhere.example/"},  # not in the allowlist
        {"egress_hosts": [f"{HOST}:80"]},
        {"slug": "Not A Slug"},
        {"slug": None},
        {"auth_mode": "oauth_pkce"},  # without its endpoints
        {"catalog_key": "slack"},
        {"transport": "stdio"},
    ],
)
def test_an_unsafe_custom_connector_is_not_recorded(world, change):
    body = {"kind": "custom", "auth_mode": "none", "slug": "chat", "display_name": "Chat",
            "endpoint_url": f"https://{HOST}/", "egress_hosts": [f"{HOST}:443"],
            **change}  # fmt: skip
    with pytest.raises(StoreError, match="Invalid request"):
        world.store.create_connector(world.owner, "k", body)
    assert world.rows("mcp_connectors") == []


def test_the_catalog_fixes_a_catalog_connector(world):
    made = world.catalog()
    assert (made["slug"], made["catalog_key"], made["state"]) == ("slack", "slack", "active")
    body = {"kind": "catalog", "catalog_key": "github", "auth_mode": "static_token"}
    for change in ({"endpoint_url": f"https://{HOST}/"}, {"catalog_key": "unknown"}):
        with pytest.raises(StoreError, match="Invalid request"):
            world.store.create_connector(world.owner, "k", {**body, **change})


def test_admission_names_the_exact_record_a_person_read(world):
    made = world.connector(admit=False)
    ident, digest = made["connector_id"], made["current_admission_digest"]
    good = {"expected_row_version": 1, "admission_digest": digest}
    admit = world.store.admit_connector
    refused("mcp_revision_conflict", admit, world.owner, ident, "a", {**good,
            "expected_row_version": 2})  # fmt: skip
    refused("mcp_digest_mismatch", admit, world.owner, ident, "b", {**good,
            "admission_digest": SHA})  # fmt: skip
    refused("human_required", admit, world.agent, ident, "c", good)
    change = {"expected_row_version": 1, "endpoint_url": f"https://{HOST}/other"}
    changed = world.store.update_connector(world.owner, ident, "d", change)[1]
    assert changed["current_admission_digest"] != digest
    refused("mcp_digest_mismatch", admit, world.owner, ident, "e", {**good,
            "expected_row_version": 2})  # fmt: skip
    after = world.admit(changed)
    assert after["state"] == "active" and after["admitted_by"] == world.owner["id"]
    assert after["admission_digest"] == changed["current_admission_digest"]
    change["expected_row_version"] = after["row_version"]
    refused("mcp_state_conflict", world.store.update_connector, world.owner, ident, "f", change)


def test_state_moves_and_health(world):
    made = world.connector()
    ident = made["connector_id"]

    def move(state, who=world.owner):
        body = {"state": state, "reason": "why"}
        return world.store.move_connector(who, ident, world.key(), body)[1]["state"]

    def handshake(who=world.agent, **body):
        return world.store.record_handshake(who, ident, world.key(), body)[1]

    good = handshake(ok=True, protocol_version="2025-06-18")
    assert good["last_handshake"]["ok"] is True and good["row_version"] == made["row_version"]
    failed = handshake(ok=False, error_code="timeout")
    assert (failed["state"], failed["state_reason"]) == ("degraded", "timeout")
    assert handshake(ok=True)["state"] == "active"
    with pytest.raises(StoreError, match="error_code"):
        handshake(ok=False)
    assert move("degraded", world.agent) == "degraded"
    assert move("quarantined", world.agent) == "quarantined"
    assert handshake(ok=True)["state"] == "quarantined"  # health never ends a quarantine
    refused("human_required", move, "active", world.agent)
    assert move("active") == "active"
    refused("mcp_state_conflict", move, "pending_admission")
    draft = world.connector("draft", admit=False)["connector_id"]
    body = {"state": "active", "reason": "skip"}
    refused("mcp_state_conflict", world.store.move_connector, world.owner, draft, "k", body)
    body["state"] = "pending_admission"
    waiting = world.store.move_connector(world.owner, draft, "k", body)[1]
    assert world.admit(waiting)["state"] == "active"


def test_revoking_a_connector_ends_its_connections_and_grants(ready):
    ident = ready.chat["connector_id"]
    done = ready.store.revoke_connector(
        ready.owner, ident, "k", {"reason": "gone", "upstream_revocation": "failed"}
    )[1]
    assert (done["state"], done["revoked_connections"], done["revoked_grants"]) == ("revoked", 1, 1)
    assert done["upstream_revocation"] == "failed"
    assert [r["state"] for r in ready.rows("mcp_connections")] == ["revoked"]
    assert [r["status"] for r in ready.rows("mcp_grants")] == ["revoked"]
    refused("grant_revoked", ready.intent, ready.call(ready.granted))
    refused("mcp_state_conflict", ready.store.revoke_connector, ready.owner, ident, "k2",
            {"reason": "again"})  # fmt: skip


def test_a_command_repeats_its_answer_and_leaves_one_audit_event(world):
    body = {"kind": "catalog", "catalog_key": "slack", "auth_mode": "static_token"}
    first = world.store.create_connector(world.owner, "same", body)
    assert world.store.create_connector(world.owner, "same", body) == first
    audit = world.env.query(
        "SELECT * FROM operator_audit_events WHERE event_type='mcp.connector_created'"
    )
    assert len(audit) == len(world.rows("mcp_connectors")) == 1
    assert json.loads(audit[0]["payload_json"])["connector_id"] == first[1]["connector_id"]


# -- tenant isolation -------------------------------------------------------------------------


def _other_owner(world):
    """The root owner of another organization."""
    stranger = world.env.other_org_human()
    world.env.execute(
        "UPDATE credentials SET kind='local_owner', parent_id=NULL, expires_at=NULL "
        "WHERE principal_id=?",
        stranger["id"],
    )
    return {**stranger, "kind": "local_owner", "parent_id": None}


def test_another_tenant_finds_nothing(ready):
    store, stranger = ready.store, _other_owner(ready)
    approval = ready.ask(ready.granted)
    connector, link = ready.chat["connector_id"], ready.bot["connection_id"]
    grant, project = ready.granted["grant_id"], ready.project
    snapshot, reason = ready.snapshot["snapshot_id"], {"reason": "x"}
    review = {"decision": "approve", "expected_catalog_sha256": SHA}
    decide = {"decision": "approve", "expected_args_sha256": ARGS}
    connection = {"connector_id": connector, "principal_kind": "service_account",
                  "external_account_label": "x", "secret": SECRET}  # fmt: skip
    for attempt in (
        lambda: store.get_connector(stranger, connector),
        lambda: store.revoke_connector(stranger, connector, "k", reason),
        lambda: store.list_snapshots(stranger, connector),
        lambda: store.get_snapshot(stranger, connector, snapshot),
        lambda: store.review_snapshot(stranger, connector, snapshot, "k", review),
        lambda: store.list_tool_policies(stranger, connector),
        lambda: store.record_snapshot(stranger, connector, "k", ready.document(ready.chat)),
        lambda: store.create_connection(stranger, "k", connection),
        lambda: store.get_connection(stranger, link),
        lambda: store.revoke_connection(stranger, link, "k", reason),
        lambda: store.list_grants(stranger, project),
        lambda: store.revoke_grant(stranger, project, grant, "k", reason),
        lambda: store.list_call_approvals(stranger, project),
        lambda: store.decide_call_approval(stranger, project, approval["approval_id"], "k", decide),
        lambda: store.list_calls(stranger, project),
        lambda: store.run_taint(stranger, project, "run-1"),
    ):
        with pytest.raises(NotFound):
            attempt()
    assert store.list_connectors(stranger)["connectors"] == []
    assert store.list_connections(stranger)["connections"] == []
    # The same grant id under the stranger's own project is not found either.
    with pytest.raises(NotFound):
        store.revoke_grant(stranger, "project_other_org", grant, "k", reason)


def test_slugs_are_unique_per_tenant_only(world):
    world.catalog()
    body = {"kind": "catalog", "catalog_key": "slack", "auth_mode": "static_token"}
    assert world.store.create_connector(_other_owner(world), "k", body)[0] == 201


def test_only_people_change_authority_and_only_scoped_agents_call(ready):
    store, agent, project = ready.store, ready.agent, ready.project
    snapshot = ready.snapshot
    for attempt in (
        lambda: store.create_connector(agent, "k", {"kind": "catalog", "catalog_key": "slack",
                                                    "auth_mode": "static_token"}),
        lambda: store.list_connectors(agent),
        lambda: store.set_tool_policy(agent, snapshot["connector_id"], "k",
                                      {"snapshot_id": snapshot["snapshot_id"],
                                       "upstream_name": "read"}),
        lambda: ready.grant(ready.bot, agent),
        lambda: store.revoke_grant(agent, project, ready.granted["grant_id"], "k",
                                   {"reason": "x"}),
        lambda: store.list_calls(agent, project),
    ):  # fmt: skip
        refused("human_required", attempt)
    unscoped = ready.env.agent(["loop:pause"], "unscoped")
    moved = {**agent, "agent_destination": "elsewhere.local"}
    for who in (ready.owner, unscoped, moved):
        with pytest.raises(Forbidden):
            ready.intent(ready.call(ready.granted), who=who)
    assert ready.rows("mcp_call_ledger") == []


# -- snapshots and drift ----------------------------------------------------------------------


def test_snapshots_count_up_and_a_review_names_what_was_read(world):
    chat = world.connector()
    first = world.observe(chat)
    assert (first["seq"], first["status"], first["recorded"]) == (1, "pending_review", True)
    again = world.observe(chat)
    assert (again["snapshot_id"], again["recorded"]) == (first["snapshot_id"], False)
    second = world.observe(chat, description="Other.")
    refused("mcp_state_conflict", world.review, first)  # superseded before it was reviewed
    refused("mcp_digest_mismatch", world.review, second, digest=SHA)
    refused("human_required", world.review, second, who=world.agent)
    approved = world.review(second)
    assert (approved["status"], approved["reviewed_by"]) == ("approved", world.owner["id"])
    refused("mcp_state_conflict", world.review, second)
    third = world.observe(chat, description="Third.")
    assert world.review(third, "reject")["status"] == "rejected"
    fourth = world.observe(chat, description="Fourth.")
    world.review(fourth)
    listed = world.store.list_snapshots(world.owner, chat["connector_id"])["snapshots"]
    assert [(r["seq"], r["status"]) for r in listed] == [
        (4, "approved"), (3, "rejected"), (2, "superseded"), (1, "superseded"),
    ]  # fmt: skip
    assert "tools" not in listed[0]
    full = world.store.get_snapshot(world.owner, chat["connector_id"], fourth["snapshot_id"])
    assert [tool["upstream_name"] for tool in full["tools"]] == ["post", "read"]


def test_a_damaged_or_foreign_snapshot_is_refused(world):
    chat, other = world.connector(), world.connector("other")
    document = world.document(chat)
    for bad in ({**document, "protocol_version": "x"}, {}, None):
        with pytest.raises(StoreError, match="snapshot"):
            world.store.record_snapshot(world.owner, chat["connector_id"], "k", bad)
    with pytest.raises(StoreError, match="another connector"):
        world.store.record_snapshot(world.owner, other["connector_id"], "k", document)


def test_a_changed_tool_is_quarantined_until_a_person_reviews_it(ready):
    chat, before = ready.chat, ready.policies(ready.chat)
    assert ready.observe(chat)["drift"]["has_drift"] is False
    seen = ready.observe(chat, who=ready.agent, description="Now does more.")
    assert seen["drift"]["quarantined_tools"] == ["post", "read"] and seen["recorded"]
    assert ready.store.get_connector(ready.owner, chat["connector_id"])["state"] == "active"
    refused("connector_quarantined", ready.intent, ready.call(ready.granted))
    # A server that goes back to what was approved still needs a person to say so.
    back = ready.observe(chat)
    assert back["recorded"] is True and back["status"] == "pending_review"
    assert ready.policies(chat)["read"]["quarantined"] is True
    ready.review(back)
    after = ready.policies(chat)
    assert after["read"]["quarantined"] is False
    assert after["read"]["tool_sha256"] == before["read"]["tool_sha256"]
    assert after["read"]["snapshot_id"] == back["snapshot_id"]
    changed = ready.observe(chat, description="Third.")
    ready.review(changed)
    assert ready.policies(chat)["read"]["tool_sha256"] != before["read"]["tool_sha256"]
    assert ready.intent(ready.call(ready.granted))["replayed"] is False


def test_added_and_removed_tools(ready):
    seen = ready.observe(ready.chat, tools=("read", "delete"))
    assert seen["drift"]["added_tools"] == ["delete"]
    assert seen["drift"]["quarantined_tools"] == ["post"]
    held = {name: row["quarantined"] for name, row in ready.policies(ready.chat).items()}
    assert held == {"post": True, "read": False}  # the added tool has no policy
    ready.review(seen)
    held = {name: row["quarantined"] for name, row in ready.policies(ready.chat).items()}
    assert held == {"post": True, "read": False}


def test_a_changed_server_quarantines_the_connector(ready):
    ident = ready.chat["connector_id"]
    seen = ready.observe(ready.chat, version="2")
    assert seen["drift"]["connector_changes"] == ["server_info"]
    row = ready.store.get_connector(ready.owner, ident)
    assert (row["state"], row["state_reason"]) == ("quarantined", "schema_drift")
    refused("connector_quarantined", ready.intent, ready.call(ready.granted))
    body = {"state": "active", "reason": "looks fine"}
    refused("connector_quarantined", ready.store.move_connector, ready.owner, ident, "k", body)
    ready.review(seen)
    assert ready.store.get_connector(ready.owner, ident)["state"] == "active"
    assert ready.intent(ready.call(ready.granted))["call"]["outcome"] == "intent"


# -- tool policies ----------------------------------------------------------------------------


def test_a_policy_starts_at_the_worst_case_and_loosening_is_confirmed(world):
    chat = world.connector()
    snapshot = world.observe(chat)
    refused("mcp_state_conflict", world.policy, snapshot, "read")  # not approved yet
    snapshot = world.review(snapshot)
    made = world.policy(snapshot, "read", confirm=False)
    assert (made["effect_class"], made["idempotency_mode"], made["data_class_out"]) == (
        "destructive_or_financial", "none", "private",
    )  # fmt: skip
    assert made["exposed_name"] == READ and made["loosened"] == []
    error = refused("tool_policy_loosening", world.policy, snapshot, "read", "read_only", False)
    assert "effect_class" in str(error)
    lowered = world.policy(snapshot, "read", "read_only", data_class_out="public")
    assert lowered["loosened"] == ["effect_class", "data_class_out"]
    raised = world.policy(snapshot, "read", "write_external", confirm=False, enabled=False)
    assert raised["loosened"] == [] and raised["enabled"] is False
    assert raised["data_class_out"] == "public"  # an omitted field stays
    assert raised["policy_id"] == made["policy_id"]
    with pytest.raises(NotFound):
        world.policy(snapshot, "unknown")


def test_the_catalog_floor_holds(world):
    slack = world.catalog("snowflake")
    snapshot = world.review(world.observe(slack, tools=("execute_sql", "insert_rows", "new")))
    assert world.policy(snapshot, "insert_rows", confirm=False)["effect_class"] == "write_external"
    refused("below_catalog_floor", world.policy, snapshot, "insert_rows", "read_only")
    refused("below_catalog_floor", world.policy, snapshot, "new", "read_only")
    refused("structural_limit_required", world.policy, snapshot, "execute_sql", "read_only")
    body = {"snapshot_id": snapshot["snapshot_id"], "upstream_name": "execute_sql",
            "effect_class": "read_only", "confirm_loosening": True}  # fmt: skip
    lowered = world.store.set_tool_policy(
        world.owner, slack["connector_id"], "k", body, structural_effect_limit="read_only"
    )[1]
    assert lowered["effect_class"] == "read_only"
    with pytest.raises(StoreError, match="idempotency_mode"):
        world.policy(snapshot, "insert_rows", idempotency_mode="native")


def test_exposed_names_are_unique_fixed_and_not_sealed(world):
    chat, other = world.connector(), world.connector("other")
    first = world.review(world.observe(chat, tools=("post", "get_score")))
    second = world.review(world.observe(other))
    world.policy(first, "post")
    refused("mcp_name_taken", world.policy, second, "post", alias=POST)
    refused("mcp_name_taken", world.policy, first, "post", alias="mcp_chat_send")
    refused("name_conflicts_sealed_policy", world.policy, first, "get_score")
    named = world.policy(first, "get_score", alias="mcp_chat_points")
    assert named["exposed_name"] == "mcp_chat_points"
    assert named["alias_set_by"] == world.owner["id"]
    with pytest.raises(StoreError, match="alias"):
        world.policy(second, "post", alias="post")


# -- connections ------------------------------------------------------------------------------


def test_a_connection_is_usable_once_its_maker_confirms_the_account(world):
    chat = world.connector()
    made = world.link(chat, confirm=False)
    ident, confirm = made["connection_id"], world.store.confirm_connection
    assert (made["state"], made["owner_principal_id"]) == ("pending", None)
    refused("external_account_mismatch", confirm, world.owner, ident, "a",
            {"expected_account_label": "Bot@chat"})  # fmt: skip
    label = {"expected_account_label": "bot@chat"}
    with pytest.raises(NotFound):
        confirm(world.alice, ident, "b", label)
    refused("connection_not_active", world.grant, made)
    assert confirm(world.owner, ident, "c", label)[1]["state"] == "active"
    refused("mcp_state_conflict", confirm, world.owner, ident, "d", label)
    refused("user_delegated_unavailable", world.personal, chat, world.alice)
    body = {"connector_id": chat["connector_id"], "principal_kind": "service_account",
            "external_account_label": "x"}  # fmt: skip
    with pytest.raises(StoreError, match="secret"):
        world.store.create_connection(world.owner, "e", body)
    with pytest.raises(StoreError, match="Invalid request"):
        world.store.create_connection(world.owner, "f", {**body, "token": "synthetic"})


def test_connections_are_listed_paged_moved_and_revoked(ready):
    other = ready.connector("other")
    more = [ready.link(ready.chat) for _ in range(2)]
    ready.link(other)
    listing = ready.store.list_connections
    ident = ready.chat["connector_id"]
    page = listing(ready.owner, connector_id=ident, limit=2)
    rest = listing(ready.owner, connector_id=ident, limit=2, cursor=page["next_cursor"])
    found = [row["connection_id"] for row in page["connections"] + rest["connections"]]
    expected = [more[1], more[0], ready.bot]
    assert found == [row["connection_id"] for row in expected]
    assert len(listing(ready.owner)["connections"]) == 4
    link = ready.bot["connection_id"]

    def move(state, who):
        body = {"state": state, "reason": "expired"}
        return ready.store.move_connection(who, link, ready.key(), body)[1]["state"]

    assert move("reauth_required", ready.agent) == "reauth_required"
    refused("connection_not_active", ready.intent, ready.call(ready.granted))
    refused("human_required", move, "active", ready.agent)
    assert move("active", ready.owner) == "active"
    done = ready.store.revoke_connection(ready.owner, link, "k", {"reason": "left"})[1]
    assert (done["state"], done["revoke_reason"], done["revoked_grants"]) == ("revoked", "left", 1)
    assert done["upstream_revocation"] == "not_attempted"
    grants = ready.store.list_grants(ready.owner, ready.project)["grants"]
    assert [(g["status"], g["revoke_reason"]) for g in grants] == [("revoked", "left")]
    refused("mcp_state_conflict", ready.store.revoke_connection, ready.owner, link, "k2",
            {"reason": "again"})  # fmt: skip


# -- grants -----------------------------------------------------------------------------------


def test_a_grant_records_canonical_terms(ready):
    grant = ready.granted
    row = ready.rows("mcp_grants")[0]
    assert grant["terms_sha256"] == canonical_digest(mcp_connector_store.grant_terms(row))
    assert grant["tool_names"] == [POST, READ] and grant["expired"] is False
    assert grant["delegating_user_id"] is None and grant["granted_by"] == ready.owner["id"]
    record = mcp_connector_store.grant_record(row)
    assert grant_terms_problem(record) is None and grant_terms_problem(None)
    same = {"expires_at": grant["expires_at"]}
    twin = ready.grant(ready.bot, tool_names=[READ, POST, READ], **same)
    assert twin["terms_sha256"] == grant["terms_sha256"]
    assert (
        ready.grant(ready.bot, max_calls_per_day=11, **same)["terms_sha256"]
        != (grant["terms_sha256"])
    )


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"allow_unattended": True}, "grant_invalid"),
        ({"tool_class": "read_only"}, "grant_invalid"),
        ({"tool_names": None}, "grant_invalid"),
        ({"expires_at": LONG_AGO}, "grant_invalid"),
        ({"tool_names": ["mcp_chat_unknown"]}, "tool_not_allowed"),
    ],
)
def test_invalid_grants_are_refused(ready, changes, code):
    refused(code, ready.grant, ready.bot, **changes)
    assert len(ready.rows("mcp_grants")) == 1


def test_a_grant_is_for_a_live_agent_of_the_project(ready):
    for principal in (ready.alice, ready.env.other_org_agent()):
        with pytest.raises(NotFound):
            ready.grant(ready.bot, agent=principal)
    with pytest.raises(StoreError, match="expires_at"):
        ready.grant(ready.bot, expires_at=None)


def test_only_its_person_grants_a_personal_connection_and_briefly(personal):
    names = ["mcp_slack_list_channels"]
    assert personal.granted["delegating_user_id"] == personal.alice["id"]
    refused("delegator_mismatch", personal.grant, personal.hers, personal.owner, tool_names=names)
    refused("grant_invalid", personal.grant, personal.hers, personal.alice, tool_names=names,
            expires_at=_in(days=31))  # fmt: skip


def test_grants_are_filtered_paged_and_revoked(ready):
    other = ready.grant(ready.link(ready.chat))
    more = ready.grant(ready.bot)
    listing = ready.store.list_grants
    link = ready.bot["connection_id"]
    page = listing(ready.owner, ready.project, connection_id=link, limit=1)
    assert [g["grant_id"] for g in page["grants"]] == [more["grant_id"]]
    page = listing(ready.owner, ready.project, connection_id=link, cursor=page["next_cursor"])
    assert [g["grant_id"] for g in page["grants"]] == [ready.granted["grant_id"]]
    revoke = ready.store.revoke_grant
    done = revoke(ready.alice, ready.project, more["grant_id"], "k", {"reason": "done"})[1]
    assert (done["status"], done["revoked_by"]) == ("revoked", ready.alice["id"])
    refused("grant_revoked", revoke, ready.owner, ready.project, more["grant_id"], "k",
            {"reason": "done"})  # fmt: skip
    active = listing(ready.owner, ready.project, status="active")["grants"]
    assert {g["grant_id"] for g in active} == {other["grant_id"], ready.granted["grant_id"]}


def test_an_agent_finds_its_live_grants_for_a_tool(ready):
    by_class = ready.grant(ready.bot, tool_names=None, tool_class="read_only")

    def found(tool, who=ready.agent):
        rows = ready.store.active_grants(who, ready.project, tool)
        return [(row["grant_id"], row["calls_today"]) for row in rows]

    ready.intent(ready.call(ready.granted))
    named = ready.granted["grant_id"]
    assert found(READ) == [(named, 1), (by_class["grant_id"], 0)]
    assert found(POST) == [(named, 1)]
    assert found("mcp_chat_unknown") == []
    assert found(READ, ready._enrol("second")) == []
    ready.age("mcp_grants", "grant_id", named, LONG_AGO)
    assert found(POST) == []
    refused("grant_expired", ready.intent, ready.call(ready.granted), "call-2")


# -- OAuth sign-in ----------------------------------------------------------------------------


@pytest.fixture
def oauth(world):
    world.chat = world.connector(auth="oauth_pkce")
    return world


def _start(world, who=None, state=STATE, **target):
    body = {"connector_id": world.chat["connector_id"], "code_challenge": "c" * 43,
            "redirect_uri": "https://tessera.example/callback", "requested_scopes": ["read"],
            **(target or {"principal_kind": "service_account"})}  # fmt: skip
    return world.store.start_oauth_flow(who or world.owner, world.key(), state, NONCE, body)[1]


def _exchange(world, flow, account=SHA, label="bot@chat", version=1):
    return world.store.record_oauth_exchange(flow["flow_id"], {
        "external_account_label": label, "external_account_hash": account,
        "granted_scopes": ["read"], "secret": {**SECRET, "secret_version": version},
    })  # fmt: skip


def _confirm(world, flow, who=None, label="bot@chat"):
    body = {"expected_account_label": label}
    return world.store.confirm_oauth_flow(
        who or world.owner, flow["flow_id"], world.key(), body
    )[1]  # fmt: skip


def test_a_sign_in_is_used_once_and_confirmed_by_who_started_it(oauth):
    flow = _start(oauth)
    assert flow["status"] == "pending" and "state_sha256" not in flow
    refused("oauth_flow_invalid", _exchange, oauth, flow)  # its state was not used yet
    for other in (None, "", "m" * 43):  # another browser uses nothing up
        refused("oauth_flow_invalid", oauth.store.consume_oauth_state, STATE, other)
    used = oauth.store.consume_oauth_state(STATE, NONCE)
    assert used["flow_id"] == flow["flow_id"] and used["consumed_at"]
    refused("oauth_flow_invalid", oauth.store.consume_oauth_state, STATE, NONCE)
    refused("oauth_flow_invalid", _confirm, oauth, flow)
    assert _exchange(oauth, flow)["status"] == "exchanged"
    link = oauth.rows("mcp_connections")[0]
    assert (link["state"], link["confirmed_at"]) == ("pending", None)
    with pytest.raises(NotFound):
        _confirm(oauth, flow, oauth.alice)
    refused("external_account_mismatch", _confirm, oauth, flow, label="Bot@chat")
    done = _confirm(oauth, flow)
    assert (done["state"], done["secret_version"]) == ("active", 1)
    refused("oauth_flow_invalid", _confirm, oauth, flow)
    refused("oauth_flow_invalid", _start, oauth)  # the state cannot start another


def test_the_raw_state_is_stored_nowhere(oauth):
    _start(oauth)
    files = list(oauth.env.state.glob("tessera.sqlite3*"))
    assert files and not any(STATE.encode() in file.read_bytes() for file in files)


def test_a_sign_in_lapses_after_ten_minutes(oauth):
    flow = _start(oauth)
    lifetime = datetime.fromisoformat(flow["expires_at"]) - datetime.fromisoformat(
        flow["created_at"]
    )
    assert lifetime == timedelta(minutes=10)
    oauth.age("mcp_oauth_flows", "flow_id", flow["flow_id"], LONG_AGO)
    refused("oauth_flow_invalid", oauth.store.consume_oauth_state, STATE, NONCE)
    refused("oauth_flow_invalid", oauth.store.consume_oauth_state, "short", NONCE)
    assert oauth.store.expire_lapsed() == {"approvals": 0, "oauth_flows": 1}
    assert oauth.rows("mcp_oauth_flows")[0]["status"] == "expired"


def test_signing_in_again_must_reach_the_same_account(oauth):
    first = _start(oauth)
    oauth.store.consume_oauth_state(STATE, NONCE)
    _exchange(oauth, first)
    link = _confirm(oauth, first)["connection_id"]
    for number, account in ((2, OTHER), (3, SHA)):
        state = STATE + str(number)
        flow = _start(oauth, state=state, connection_id=link)
        oauth.store.consume_oauth_state(state, NONCE)
        row = oauth.rows("mcp_connections")[0]
        assert (row["state"], row["secret_version"]) == ("active", 1)
        if account == OTHER:
            refused("external_account_mismatch", _exchange, oauth, flow, account, version=2)
            assert oauth.rows("mcp_connections")[0]["secret_version"] == 1
            continue
        _exchange(oauth, flow, version=2)
        # The new secret is not used before the person confirms it.
        assert oauth.rows("mcp_connections")[0]["state"] == "reauth_required"
        assert _confirm(oauth, flow)["secret_version"] == 2
    statuses = [row["status"] for row in oauth.rows("mcp_oauth_flows")]
    assert sorted(statuses) == ["confirmed", "confirmed", "failed"]


# -- call approvals ---------------------------------------------------------------------------


def test_an_approved_call_runs_once(ready):
    asked = ready.ask(ready.granted)
    assert (asked["status"], asked["args_preview"]) == ("pending", {"text": "hi"})
    call = ready.call(ready.granted, POST, "write_external", approval_id=asked["approval_id"])
    refused("approval_required", ready.intent, {**call, "approval_id": None})
    refused("approval_required", ready.intent, call)
    refused("mcp_digest_mismatch", ready.decide, asked, digest=SHA)
    decided = ready.decide(asked)
    assert (decided["status"], decided["decided_by"]) == ("approved", ready.owner["id"])
    refused("mcp_state_conflict", ready.decide, asked)
    made = ready.intent(call)["call"]
    assert (made["call_id"], made["approval_id"]) == (asked["call_id"], asked["approval_id"])
    row = ready.rows("mcp_call_approvals")[0]
    assert row["status"] == "consumed" and row["consumed_at"]
    refused("approval_already_used", ready.intent, call, "call-2")
    assert len(ready.rows("mcp_call_ledger")) == 1


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"args_sha256": OTHER}, "approval_mismatch"),
        ({"run_id": "run-2"}, "approval_mismatch"),
        ({"exposed_name": "mcp_chat_send"}, "tool_not_allowed"),
        ({"snapshot_id": "mcpsnap_other"}, "mcp_digest_mismatch"),
        ({"tool_sha256": OTHER}, "mcp_digest_mismatch"),
    ],
)
def test_an_approval_covers_only_its_own_call(ready, changes, code):
    asked = ready.ask(ready.granted)
    ready.decide(asked)
    call = ready.call(ready.granted, POST, "write_external", approval_id=asked["approval_id"])
    refused(code, ready.intent, {**call, **changes})
    assert ready.rows("mcp_call_approvals")[0]["status"] == "approved"  # still unused
    assert ready.rows("mcp_call_ledger") == []


@pytest.mark.parametrize("description", ["Does it.", "Changed."])
def test_an_approval_does_not_survive_a_new_pin(ready, description):
    asked = ready.ask(ready.granted)
    ready.decide(asked)
    if description == "Does it.":  # the same tool under another snapshot
        ready.observe(ready.chat, description="Changed.")
    ready.review(ready.observe(ready.chat, description=description))
    call = ready.call(ready.granted, POST, "write_external", approval_id=asked["approval_id"])
    refused("approval_mismatch", ready.intent, call)


def test_a_lapsed_or_denied_approval_is_refused(ready):
    first, second, third = (ready.ask(ready.granted) for _ in range(3))
    ready.decide(first)
    for asked in (first, second):
        ready.age("mcp_call_approvals", "approval_id", asked["approval_id"], LONG_AGO)
    refused("approval_expired", ready.decide, second)
    ready.decide(third, decision="deny")
    for asked, code in ((first, "approval_expired"), (third, "approval_denied")):
        call = ready.call(ready.granted, POST, "write_external", approval_id=asked["approval_id"])
        refused(code, ready.intent, call)

    def listed(status):
        rows = ready.store.list_call_approvals(ready.owner, ready.project, status=status)
        return {row["approval_id"] for row in rows["approvals"]}

    lapsed = {first["approval_id"], second["approval_id"]}
    for _ in range(2):  # the same before and after the expiry is recorded
        assert (listed("expired"), listed("pending"), listed("approved")) == (lapsed, set(), set())
        ready.store.expire_lapsed()
    assert listed("denied") == {third["approval_id"]} and len(listed(None)) == 3
    with pytest.raises(StoreError, match="7 days"):
        ready.ask(ready.granted, expires_at=_in(days=8))


def test_only_the_connections_person_approves_and_no_agent_does(personal):
    tool = "mcp_slack_post_message"
    asked = personal.ask(personal.granted, tool)
    assert asked["required_approver_id"] == personal.alice["id"]
    for who, code in (
        (personal.owner, "approver_not_delegator"),
        (personal.bob, "approver_not_delegator"),
        (personal.agent, "self_approval"),
        (personal._enrol("second"), "human_required"),
    ):
        refused(code, personal.decide, asked, who)
        refused(code, personal.decide, asked, who, decision="deny")
    assert personal.decide(asked, personal.alice)["status"] == "approved"


def test_an_approval_links_only_to_the_agents_own_request(ready):
    insert = (
        "INSERT INTO owner_decision_requests (request_id, org_id, project_id, subject_kind, "
        "subject_id, subject_digest, title, question, reasons_json, risk, requested_by, "
        "context_digests_json, state, created_at, updated_at) VALUES (?,?,?,'mcp_call','x','d',"
        "'t','q','[]','low',?,'[]','open','t','t')"
    )
    org = ready.owner["org_id"]
    ready.env.execute(insert, "owner_request_1", org, ready.project, ready.agent["id"])
    ready.env.execute(insert, "owner_request_2", org, ready.project, "somebody")
    linked = ready.ask(ready.granted, owner_decision_request_id="owner_request_1")
    assert linked["owner_decision_request_id"] == "owner_request_1"
    with pytest.raises(NotFound):
        ready.ask(ready.granted, owner_decision_request_id="owner_request_2")
    read = ready.store.get_call_approval
    assert read(ready.agent, ready.project, linked["approval_id"]) == linked
    with pytest.raises(NotFound):
        read(ready._enrol("second"), ready.project, linked["approval_id"])


# -- the call ledger --------------------------------------------------------------------------


def test_a_call_is_recorded_before_it_is_sent_and_completed_once(ready):
    call = ready.call(ready.granted)
    made = ready.intent(call)
    row = made["call"]
    assert made["replayed"] is False and row["outcome"] == "intent"
    assert row["acting_agent_id"] == ready.agent["id"]
    assert row["connection_principal_kind"] == "service_account"
    assert (row["tool_name"], row["upstream_tool_name"]) == (READ, "read")
    assert ready.intent(call) == {"call": row, "replayed": True}  # not known yet: never re-sent
    ended = ready.complete(row["call_id"], result={"text": "hello"}, egress_host=HOST,
                           request_bytes=10, response_bytes=20)  # fmt: skip
    assert ended["outcome"] == "succeeded" and "result" not in ended
    replay = ready.intent(call)
    assert replay["replayed"] is True and replay["call"]["result"] == {"text": "hello"}
    assert replay["call"]["result_sha256"] == ended["result_sha256"]
    same = ready.complete(row["call_id"], result={"text": "hello"}, egress_host=HOST,
                          request_bytes=10, response_bytes=20)  # fmt: skip
    assert same == ended
    refused("invalid_transition", ready.complete, row["call_id"], "failed_definite")
    assert ready.events()[-2:] == ["mcp.call_intent", "mcp.call_completed"]
    assert len(ready.rows("mcp_call_ledger")) == 1
    assert ready.store.get_connector(ready.owner, ready.chat["connector_id"])["last_used_at"]


@pytest.mark.parametrize("outcome", ["failed_definite", "outcome_unknown", "refused"])
def test_other_outcomes_are_final_too(ready, outcome):
    call_id = ready.intent(ready.call(ready.granted))["call"]["call_id"]
    code = {"refusal_code": "killed"} if outcome == "refused" else {}
    assert ready.complete(call_id, outcome, **code)["outcome"] == outcome
    refused("invalid_transition", ready.complete, call_id)
    tainted = ready.store.run_taint(ready.agent, ready.project, "run-1")
    assert bool(tainted) is (outcome != "refused")  # nothing came back from a call not sent


@pytest.mark.parametrize("stage", ["ledger", "connector", "event", "idempotency"])
def test_a_fault_leaves_no_part_of_an_intent(ready, monkeypatch, stage):
    asked = ready.ask(ready.granted)
    ready.decide(asked)
    call = ready.call(ready.granted, POST, "write_external", approval_id=asked["approval_id"])
    before = {name: len(ready.rows(name)) for name in ("events", "idempotency")}

    class Fault(Exception):
        pass

    def fail(*args, **kwargs):
        raise Fault

    if stage == "ledger":
        monkeypatch.setattr(mcp_connector_store, "_insert", fail)
    elif stage == "connector":
        monkeypatch.setattr(ready.store, "_record", fail)
    elif stage == "event":
        real = ready.store._event

        def after_event(*args, **kwargs):
            real(*args, **kwargs)
            raise Fault

        monkeypatch.setattr(ready.store, "_event", after_event)
    else:  # the last write, after the command itself succeeded
        ready.env.execute(
            "CREATE TRIGGER fault BEFORE INSERT ON idempotency WHEN NEW.idempotency_key='call-1' "
            "BEGIN SELECT RAISE(ABORT, 'fault'); END"
        )
    with pytest.raises(Exception) as caught:  # noqa: B017 - the fault or SQLite's report of it
        ready.intent(call)
    assert not isinstance(caught.value, StoreError)
    monkeypatch.undo()
    if stage == "idempotency":
        ready.env.execute("DROP TRIGGER fault")
    assert ready.rows("mcp_call_ledger") == []
    assert {name: len(ready.rows(name)) for name in before} == before
    assert ready.rows("mcp_call_approvals")[0]["status"] == "approved"
    assert ready.intent(call)["replayed"] is False  # and it can still be made


def test_one_key_is_one_call_in_the_project(ready):
    call = ready.call(ready.granted)
    ready.intent(call)
    for change in ({"args_sha256": OTHER}, {"exposed_name": POST}):
        refused("idempotency_key_reused", ready.intent, {**call, **change})
    second = ready._enrol("second")
    theirs = ready.call(ready.grant(ready.bot, agent=second))
    refused("idempotency_key_reused", ready.intent, theirs, who=second)
    with pytest.raises(NotFound):  # nor does it use another agent's grant
        ready.intent(call, "call-2", who=second)
    with pytest.raises(StoreError, match="idempotency key"):
        ready.intent(ready.call(ready.granted, POST, "write_external"), None)
    assert ready.intent(call, None)["replayed"] is False
    assert ready.intent(call, None)["replayed"] is False


def test_the_same_call_at_once_is_let_through_once(ready):
    call = ready.call(ready.granted)
    stores = [McpConnectorStore(ready.env.state) for _ in range(4)]

    def send(store):
        return store.record_call_intent(ready.agent, ready.project, "call-1", call)[1]

    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(send, stores))
    assert sorted(answer["replayed"] for answer in answers) == [False, True, True, True]
    assert len({answer["call"]["call_id"] for answer in answers}) == 1


def test_the_daily_quota_holds_and_refusals_do_not_use_it(ready):
    grant = ready.grant(ready.bot, max_calls_per_day=2)
    call = ready.call(grant)
    ready.intent(call, "q-1")
    refusal = {"run_id": "run-1", "run_root_id": "run-1", "exposed_name": READ,
               "refusal_code": "approval_required", "grant_id": grant["grant_id"]}  # fmt: skip
    ready.store.record_refused_call(ready.agent, ready.project, "r-1", refusal)
    ready.intent(call, "q-2")
    refused("grant_quota_exceeded", ready.intent, call, "q-3")
    assert ready.intent(call, "q-1")["replayed"] is True


def test_a_call_is_checked_again_when_it_is_recorded(ready):
    call = ready.call(ready.granted)
    refused("tool_not_allowed", ready.intent, ready.call(ready.granted, POST, "read_only"))
    narrow = ready.grant(ready.bot, max_effect_class="read_only")
    asked = ready.call(narrow, POST, "write_external")
    refused("effect_above_ceiling", ready.intent, asked)
    ready.policy(ready.snapshot, "read", enabled=False)
    refused("tool_not_allowed", ready.intent, call)
    ready.policy(ready.snapshot, "read", enabled=True)
    ident = ready.chat["connector_id"]
    failed = {"ok": False, "error_code": "timeout"}
    ready.store.record_handshake(ready.owner, ident, "h", failed)
    refused("connector_degraded", ready.intent, ready.call(ready.granted, POST, "write_external"))
    assert ready.intent(call)["replayed"] is False  # a degraded connector still reads


def test_whose_account_a_personal_call_uses(personal):
    tool = "mcp_slack_list_channels"
    alice, bob = personal.alice["id"], personal.bob["id"]
    call = personal.call(personal.granted, tool)
    refused("unattended_not_granted", personal.intent, call)
    refused("delegator_mismatch", personal.intent, {**call, "on_behalf_of_principal_id": bob})
    made = personal.intent({**call, "on_behalf_of_principal_id": alice})["call"]
    assert made["delegating_user_id"] == made["on_behalf_of_principal_id"] == alice
    alone = personal.grant(personal.hers, personal.alice, tool_names=[tool],
                           max_effect_class="read_only", allow_unattended=True)  # fmt: skip
    assert personal.intent(personal.call(alone, tool), "alone")["replayed"] is False
    post = personal.call(personal.granted, "mcp_slack_post_message", "write_external",
                         on_behalf_of_principal_id=alice)  # fmt: skip
    refused("approval_required", personal.intent, post, "post")
    personal.env.execute(
        "UPDATE credentials SET revoked_at=? WHERE principal_id=?", LONG_AGO, alice
    )
    refused("delegator_access_lost", personal.intent,
            {**call, "on_behalf_of_principal_id": alice}, "later")  # fmt: skip


def test_a_refusal_is_recorded_and_does_not_take_the_key(ready):
    body = {"run_id": "run-1", "run_root_id": "run-1", "exposed_name": "mcp_chat_unknown",
            "refusal_code": "no_grant"}  # fmt: skip
    row = ready.store.record_refused_call(ready.agent, ready.project, "call-1", body)[1]
    assert (row["outcome"], row["refusal_code"], row["idempotency_key"]) == (
        "refused", "no_grant", None,
    )  # fmt: skip
    assert row["grant_id"] is None and row["finished_at"]
    assert ready.intent(ready.call(ready.granted))["replayed"] is False
    with pytest.raises(StoreError, match="refusal_code"):
        ready.store.record_refused_call(
            ready.agent, ready.project, "x", {**body, "refusal_code": "because"}
        )


def test_the_ledger_is_filtered_and_paged(personal):
    tool, alice = "mcp_slack_list_channels", personal.alice["id"]
    call = personal.call(personal.granted, tool, on_behalf_of_principal_id=alice)
    ids = [personal.intent(call, f"c-{n}")["call"]["call_id"] for n in range(3)]
    personal.complete(ids[0], result="private text")
    refusal = {"run_id": "run-1", "run_root_id": "run-1", "exposed_name": tool,
               "refusal_code": "no_grant"}  # fmt: skip
    personal.store.record_refused_call(personal.agent, personal.project, "r", refusal)

    def calls(**filters):
        return personal.store.list_calls(personal.owner, personal.project, **filters)

    assert len(calls()["calls"]) == 4
    for person in (personal.alice, personal.bob):  # only the root owner reads it
        with pytest.raises(Forbidden, match="root owner"):
            personal.store.list_calls(person, personal.project, person_id=alice)
    first = calls(person_id=alice, limit=2)
    rest = calls(person_id=alice, limit=2, cursor=first["next_cursor"])
    assert [row["call_id"] for row in first["calls"] + rest["calls"]] == ids[::-1]
    assert calls(person_id=personal.bob["id"])["calls"] == []
    assert len(calls(agent_id=personal.agent["id"])["calls"]) == 4
    assert calls(agent_id="other")["calls"] == []
    assert len(calls(connector_id=personal.chat["connector_id"])["calls"]) == 3
    done = calls(outcome="succeeded")["calls"]
    assert [row["call_id"] for row in done] == ids[:1] and "result" not in done[0]
    assert "private text" not in json.dumps([dict(row) for row in personal.rows("events")])
    assert "private text" not in json.dumps([dict(row) for row in personal.rows("idempotency")])


# -- taint ------------------------------------------------------------------------------------


def test_a_result_taints_its_run_and_taint_needs_approval(ready):
    call = ready.call(ready.granted)
    assert ready.store.run_taint(ready.agent, ready.project, "run-1") == frozenset()
    done = ready.intent(call)["call"]["call_id"]
    ready.complete(done, result="text")
    link = ready.bot["connection_id"]
    expected = {"ext_untrusted", f"ext_private:{link}"}
    assert ready.store.run_taint(ready.owner, ready.project, "run-1") == expected
    assert {row["source_call_id"] for row in ready.rows("mcp_run_taint")} == {done}
    later = ready.intent(call, "call-2")["call"]
    assert set(later["taint_labels"]) == expected  # the same connection: still allowed
    other = ready.call(ready.grant(ready.link(ready.chat)))
    refused("approval_required", ready.intent, other, "call-3")  # another connection is not
    assert ready.intent({**other, "run_root_id": "run-9"}, "call-4")["replayed"] is False


def test_taint_is_added_never_removed_and_bound_to_its_tenant(ready):
    def add(labels, who=ready.agent, run="child"):
        return ready.store.add_run_taint(who, ready.project, run, ready.key(), labels)[1]

    assert add(["ext_untrusted"])["added"] == ["ext_untrusted"]
    again = add(["ext_untrusted", "nonsense"])
    assert again["added"] == ["ext_malformed"]  # damage counts as taint
    assert again["labels"] == ["ext_malformed", "ext_untrusted"]
    assert add([])["labels"] == again["labels"]
    ready.env.execute(
        "INSERT INTO mcp_run_taint (org_id, project_id, run_root_id, label, set_at, created_at) "
        "VALUES ('org_other', 'p', 'shared', 'ext_untrusted', 't', 't')"
    )
    assert ready.store.run_taint(ready.agent, ready.project, "shared") == frozenset()
    refused("mcp_state_conflict", add, ["ext_untrusted"], run="shared")
