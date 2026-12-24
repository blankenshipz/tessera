"""Catalog entries, naming and the sealed-policy hold (MCP connector hub §2.1, §2.5, §4.1)."""

from __future__ import annotations

import copy
import hashlib
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tessera_control import mcp_catalog as catalog
from tessera_control.mcp_catalog import CatalogError, NamingError, exposed_names, load_entry
from tessera_control.mcp_catalog.slack import ENTRY as SLACK
from tessera_control.mcp_effects import EffectClass, effect_class_change_refusal

READ, IDEM, EXTERNAL, DESTRUCTIVE = tuple(EffectClass)
ENTRIES = catalog.catalog_entries()
TOOLS = [(entry, tool) for entry in ENTRIES for tool in entry.tools]
SOURCES = sorted(Path(catalog.__file__).parent.glob("*.py"))

# The reviewed class of every tool. A change here is a policy change.
CLASSES = {
    "slack": {
        READ: "list_channels read_channel_history search_messages lookup_user",
        IDEM: "add_reaction set_channel_topic",
        EXTERNAL: "post_message update_message upload_file send_direct_message",
        DESTRUCTIVE: "delete_message archive_channel invite_user remove_user admin_update_user",
    },
    "snowflake": {
        READ: "select_rows show_objects describe_object list_query_history",
        IDEM: "upsert_scratch_rows",
        EXTERNAL: "insert_rows",
        DESTRUCTIVE: "execute_sql create_object alter_object drop_object delete_rows update_rows "
        "merge_rows copy_into grant_privilege revoke_privilege resize_warehouse",
    },
    "github": {
        READ: "get_repository get_file_contents search_code list_issues list_issue_comments "
        "list_pull_requests get_pull_request",
        IDEM: "add_labels",
        EXTERNAL: "create_issue create_pull_request add_issue_comment",
        DESTRUCTIVE: "merge_pull_request delete_branch update_repository_settings",
    },
    "linear": {
        READ: "list_teams list_projects list_issues get_issue list_comments",
        EXTERNAL: "create_issue update_issue create_comment",
        DESTRUCTIVE: "delete_issue",
    },
}


def test_the_four_connectors_and_the_class_of_every_tool():
    assert [entry.catalog_key for entry in ENTRIES] == list(CLASSES)
    for entry in ENTRIES:
        found = {tool.upstream_name: tool.effect_class for tool in entry.tools}
        assert found == {
            name: effect
            for effect, names in CLASSES[entry.catalog_key].items()
            for name in names.split()
        }
        assert catalog.get_entry(entry.catalog_key) is entry
        assert entry.transport == "streamable_http"
        assert entry.module_id == f"mcp.{entry.slug}"


@pytest.mark.parametrize("key", [None, "", "Slack", "jira", 1, [], {}])
def test_unknown_key_has_no_entry(key):
    assert catalog.get_entry(key) is None


def test_every_shipped_name_is_usable_unique_and_not_held():
    names = [tool.exposed_name for _, tool in TOOLS]
    assert len(set(names)) == len(names)
    for entry, tool in TOOLS:
        assert re.fullmatch(r"[a-z][a-z0-9_]{1,63}", tool.exposed_name)
        assert tool.exposed_name == f"mcp_{entry.slug}_{tool.upstream_name}"
    for entry in ENTRIES:
        assert catalog.held_tools(entry) == {}


def test_generic_sql_is_the_worst_case_and_drops_only_with_a_limited_credential():
    sql = next(tool for _, tool in TOOLS if tool.upstream_name == "execute_sql")
    assert [tool for _, tool in TOOLS if tool.generic] == [sql]
    assert sql.effect_class is DESTRUCTIVE
    change = {
        "connector_kind": "catalog",
        "catalog_floor": sql.catalog_floor,
        "actor_kind": "human",
        "generic_tool": sql.generic,
    }
    for limit, expected in (
        (None, "structural_limit_required"),
        ("write_external", "structural_limit_required"),
        ("read_only", None),
    ):
        refusal = effect_class_change_refusal(
            sql.effect_class, READ, structural_effect_limit=limit, **change
        )
        assert refusal == expected


def test_floors_modes_and_data_classes():
    for entry, tool in TOOLS:
        assert tool.generic or tool.catalog_floor is tool.effect_class
        assert tool.data_class_out == "private"
        metered = entry.catalog_key == "snowflake"
        assert tool.cost_class == ("metered_provider" if metered else "free")
        assert tool.idempotency_mode in ("marker_reconcile", "none")
        assert (tool.reconcile_probe is None) == (tool.idempotency_mode == "none")


def test_only_reserved_example_hosts_appear_in_the_sources():
    assert len(SOURCES) >= 6
    for path in SOURCES:
        text = path.read_text(encoding="utf-8")
        for host in re.findall(r"https?://([^/\"\s]+)", text):
            assert host in ("{endpoint}", "{auth}"), path.name
        assert not re.search(
            r"\b(slack|snowflakecomputing|github|linear)\.(com|app|dev|io)\b", text
        )
    for entry in ENTRIES:
        assert all(host.endswith(".example") and port == 443 for host, port in entry.egress_hosts)


# -- naming ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "slug"),
    [
        ("Post-Message", "post_message"),
        ("chat.postMessage", "chat_postmessage"),
        ("a -- b__c", "a_b_c"),
        ("_edge_", "edge"),
        ("caf\u00e9 list", "caf_list"),
    ],
)
def test_slugify(value, slug):
    assert catalog.slugify(value) == slug


@pytest.mark.parametrize("value", ["", "--", "\u65e5\u672c", None, 3])
def test_a_name_without_a_slug_is_refused(value):
    with pytest.raises(NamingError):
        catalog.slugify(value)


def _digest(connector_id, upstream):
    return hashlib.sha256(connector_id.encode() + b"\0" + upstream.encode()).hexdigest()[:6]


def test_truncation_is_deterministic_and_stable():
    fits, long = "a" * 58, "a" * 59
    names = exposed_names("c-1", "x", [fits, long])
    assert names[fits] == f"mcp_x_{fits}"
    assert len(names[fits]) == 64
    assert names[long] == f"mcp_x_{'a' * 51}_{_digest('c-1', long)}"
    assert len(names[long]) == 64
    assert names == exposed_names("c-1", "x", [long, fits])
    assert names[long] != exposed_names("c-2", "x", [long])[long]
    # Recorded once and immutable, so the exact value is pinned.
    assert exposed_names("c-1", "x", ["b" * 80])["b" * 80].endswith(_digest("c-1", "b" * 80))


def test_collisions_get_a_suffix_whatever_the_order():
    names = exposed_names("c-1", "x", ["get-item", "get_item", "other"])
    assert names == {
        "get-item": f"mcp_x_get_item_{_digest('c-1', 'get-item')}",
        "get_item": f"mcp_x_get_item_{_digest('c-1', 'get_item')}",
        "other": "mcp_x_other",
    }
    assert names == exposed_names("c-1", "x", ["other", "get_item", "get-item"])
    taken = exposed_names("c-1", "x", ["other"], taken={"mcp_x_other"})
    assert taken == {"other": f"mcp_x_other_{_digest('c-1', 'other')}"}


def test_unresolvable_names_are_refused():
    with pytest.raises(NamingError):
        exposed_names("c-1", "x", ["same", "same"])
    with pytest.raises(NamingError):
        exposed_names(
            "c-1", "x", ["other"], taken={"mcp_x_other", f"mcp_x_other_{_digest('c-1', 'other')}"}
        )


@pytest.mark.parametrize(
    ("name", "held"),
    [
        ("mcp_x_score_model", True),
        ("mcp_x_get_holdout", True),
        ("mcp_x_sealed_rows", True),
        ("mcp_x_underscore", False),
        ("mcp_x_list_items", False),
    ],
)
def test_the_real_sealed_predicate_holds_names(name, held):
    assert catalog.sealed_policy_hold(name) == ("name_conflicts_sealed_policy" if held else None)


def test_a_held_tool_keeps_its_name_until_an_alias_is_recorded():
    raw = copy.deepcopy(SLACK)
    raw["tools"][1]["upstream_name"] = "score_message"
    raw["tools"][6]["reconcile_probe"]["upstream_tool"] = "score_message"
    held = {"mcp_slack_score_message": "name_conflicts_sealed_policy"}
    assert catalog.held_tools(load_entry(raw)) == held
    raw["tools"][1]["alias"] = "mcp_slack_rate_message"
    entry = load_entry(raw)
    assert entry.tools[1].exposed_name == entry.tools[1].alias == "mcp_slack_rate_message"
    assert catalog.held_tools(entry) == {}


def test_importing_the_catalog_does_not_load_the_agent_policy():
    code = (
        "import sys, tessera_control.mcp_catalog; "
        "sys.exit('tessera_agent.agent_policy' in sys.modules)"
    )
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0


# -- the loader fails closed -----------------------------------------------------------------


def _set(*path_and_value):
    *path, value = path_and_value

    def change(raw):
        for key in path[:-1]:
            raw = raw[key]
        raw[path[-1]] = value

    return change


def _drop(*path):
    def change(raw):
        for key in path[:-1]:
            raw = raw[key]
        del raw[path[-1]]

    return change


ENDPOINT = "https://mcp.slack.example"
BAD = {
    "class unknown": _set("tools", 0, "possible_effects", ("read",)),
    "class absent": _set("tools", 0, "possible_effects", ()),
    "class unlisted": _drop("tools", 0, "possible_effects"),
    "floor unknown": _set("tools", 0, "catalog_floor", None),
    "floor below": _set("tools", 10, "catalog_floor", "read_only"),
    "floor above": _set("tools", 0, "catalog_floor", "write_external"),
    "generic read": _set("tools", 0, "generic", True),
    "generic unread": _set("tools", 0, "generic", None),
    "mode unknown": _set("tools", 0, "idempotency_mode", "maybe"),
    "mode absent": _set("tools", 0, "idempotency_mode", None),
    "probe absent": _set("tools", 0, "idempotency_mode", "marker_reconcile"),
    "probe unused": _set("tools", 6, "idempotency_mode", "none"),
    "probe writes": _set("tools", 6, "reconcile_probe", "upstream_tool", "delete_message"),
    "probe missing": _set("tools", 6, "reconcile_probe", "upstream_tool", "nothing"),
    "data sealed": _set("tools", 0, "data_class_out", "sealed"),
    "cost unknown": _set("tools", 0, "cost_class", "cheap"),
    "name empty": _set("tools", 0, "upstream_name", "--"),
    "name twice": _set("tools", 0, "upstream_name", "add_reaction"),
    "alias unprefixed": _set("tools", 0, "alias", "slack_list"),
    "alias upper": _set("tools", 0, "alias", "mcp_Slack"),
    "alias long": _set("tools", 0, "alias", "mcp_" + "a" * 61),
    "alias taken": _set("tools", 0, "alias", "mcp_slack_add_reaction"),
    "tool field": _set("tools", 0, "note", "x"),
    "tools empty": _set("tools", ()),
    "entry field": _set("note", "x"),
    "entry short": _drop("slug"),
    "key": _set("catalog_key", "Slack"),
    "slug": _set("slug", "my-slack"),
    "slug empty": _set("slug", ""),
    "transport": _set("transport", "stdio"),
    "http": _set("endpoint_url", "http://mcp.slack.example/mcp"),
    "port": _set("endpoint_url", ENDPOINT + ":8443/mcp"),
    "port text": _set("endpoint_url", ENDPOINT + ":x/mcp"),
    "userinfo": _set("endpoint_url", "https://a@mcp.slack.example/mcp"),
    "query": _set("endpoint_url", ENDPOINT + "/mcp?a=b"),
    "ip": _set("endpoint_url", "https://203.0.113.5/mcp"),
    "ipv6": _set("endpoint_url", "https://[2001:db8::1]/mcp"),
    "real host": _set("endpoint_url", "https://mcp.invalid/mcp"),
    "lookalike": _set("endpoint_url", "https://notexample.com/mcp"),
    "url type": _set("endpoint_url", None),
    "endpoint not in egress": _set("endpoint_url", "https://other.example/mcp"),
    "egress port": _set("egress_hosts", (("mcp.slack.example", 80), ("auth.slack.example", 443))),
    "egress ip": _set("egress_hosts", (("203.0.113.5", 443),)),
    "egress unused": _set(
        "egress_hosts", tuple((f"{name}.slack.example", 443) for name in ("mcp", "auth", "more"))
    ),
    "egress many": _set("egress_hosts", tuple((f"h{i}.example", 443) for i in range(33))),
    "auth unknown": _set("auth_modes", ("password",)),
    "auth unhashable": _set("auth_modes", ([],)),
    "auth without metadata": _set("oauth", None),
    "metadata without auth": _set("auth_modes", ("static_token",)),
    "metadata host": _set("oauth", "token_url", "https://other.example/token"),
}


@pytest.mark.parametrize("change", BAD.values(), ids=BAD.keys())
def test_a_bad_entry_is_refused(change):
    raw = copy.deepcopy(SLACK)
    load_entry(raw)
    change(raw)
    with pytest.raises(CatalogError):
        load_entry(raw)


@pytest.mark.parametrize("raw", [None, [], "slack", {}])
def test_a_non_entry_is_refused(raw):
    with pytest.raises(CatalogError):
        load_entry(raw)


def test_reserved_domains_are_accepted():
    for host in ("example.com", "mcp.example.org", "a.b.example.net", "mcp.example"):
        raw = copy.deepcopy(SLACK)
        raw["endpoint_url"] = f"https://{host}:443/mcp"
        raw["egress_hosts"] = ((host, 443), ("auth.slack.example", 443))
        assert load_entry(raw).endpoint_url == raw["endpoint_url"]


def test_entries_may_not_share_a_key_slug_or_name():
    other = copy.deepcopy(SLACK)
    with pytest.raises(CatalogError, match="catalog key"):
        catalog.load_catalog([SLACK, other])
    other["catalog_key"] = "other"
    with pytest.raises(CatalogError, match="slug"):
        catalog.load_catalog([SLACK, other])
    other["slug"] = "other"
    assert len(catalog.load_catalog([SLACK, other])) == 2
    other["tools"][0]["alias"] = "mcp_slack_list_channels"
    with pytest.raises(CatalogError, match="exposed name"):
        catalog.load_catalog([SLACK, other])
