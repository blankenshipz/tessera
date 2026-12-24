"""Exposed tool names: shape, stability, collisions and the sealed-tool policy."""

from __future__ import annotations

import hashlib
import json
import random
import re
import subprocess
import sys
from dataclasses import FrozenInstanceError

from mcp_required import require_mcp

require_mcp()

import pytest  # noqa: E402

from tessera_agent.agent_policy import AgentPolicy, sealed_refusal  # noqa: E402
from tessera_mcp_broker import (  # noqa: E402
    InvalidName,
    NameCollision,
    NameConflictsSealedPolicy,
    ToolNotPinned,
    build_snapshot,
    is_sealed_name,
    map_tool_names,
    module_id,
)

from .conftest import CONNECTOR, CONNECTOR_ID, HOST, LIST_TOOL  # noqa: E402

PATTERN = re.compile(r"[a-z][a-z0-9_]{1,63}")
HELD = "name_conflicts_sealed_policy"


def _names(names, *, connector=CONNECTOR, connector_id=CONNECTOR_ID, **options):
    mapping = map_tool_names(connector_id, connector, names, **options)
    return {tool.upstream_name: tool.exposed_name for tool in mapping.tools}


def _suffix(upstream, connector_id=CONNECTOR_ID):
    return "_" + hashlib.sha256(f"{connector_id}\0{upstream}".encode()).hexdigest()[:6]


def _snapshot(names, **options):
    return build_snapshot(
        connector_id=CONNECTOR_ID,
        connector=CONNECTOR,
        server_info={"name": "fake-server", "version": "1"},
        protocol_version="2025-11-25",
        tls_host_set=[HOST],
        tools=[{**LIST_TOOL, "name": name} for name in names],
        **options,
    )


# --- Shape and stability -----------------------------------------------------------------------


def test_every_generated_name_matches_the_profile_pattern():
    rng = random.Random(7)
    alphabet = "abcXYZ019_-./ :\u00e9\u4e2d\U0001f600"
    names = {"".join(rng.choices(alphabet, k=rng.randint(1, 120))) for _ in range(400)}
    names |= {"x" * 256, "---", "\u4e2d\u6587", "9lives", "_", "A" * 49, "a" * 53, "a" * 52}
    for connector in ("example", "9 Lives & Co.", "x" * 64):
        exposed = _names(names, connector=connector)
        assert set(exposed) == names
        assert len(set(exposed.values())) == len(names)
        for name in exposed.values():
            assert PATTERN.fullmatch(name) and name.startswith("mcp_"), name


def test_simple_names_are_readable_slugs():
    assert _names(["Echo Text", "list-items", "a..B"]) == {
        "Echo Text": "mcp_example_echo_text",
        "list-items": "mcp_example_list_items",
        "a..B": "mcp_example_a_b",
    }
    assert module_id("Example Co.") == "mcp.example_co"


def test_names_do_not_depend_on_listing_order():
    names = ["get item", "get-item", "get_item", "other", "z" * 100, "Z" * 100]
    expected = _names(names)
    for seed in range(20):
        shuffled = names[:]
        random.Random(seed).shuffle(shuffled)
        assert _names(shuffled) == expected


def test_names_are_the_same_in_another_process():
    names = ["get item", "get-item", "list", "long" * 40]
    code = (
        "import json, sys; from tessera_mcp_broker import map_tool_names as m;"
        "print(json.dumps({t.upstream_name: t.exposed_name"
        " for t in m(*json.loads(sys.argv[1])).tools}))"
    )
    arguments = json.dumps([CONNECTOR_ID, CONNECTOR, names[::-1]])
    done = subprocess.run(
        [sys.executable, "-c", code, arguments], capture_output=True, text=True, check=True
    )
    assert json.loads(done.stdout) == _names(names)


# --- Suffixes ----------------------------------------------------------------------------------


def test_only_a_name_over_64_characters_is_cut_and_suffixed():
    prefix = "mcp_example_"
    fits, long = "a" * (64 - len(prefix)), "a" * (65 - len(prefix))
    exposed = _names([fits, long])
    assert exposed[fits] == prefix + fits
    assert exposed[long] == (prefix + long)[:57] + _suffix(long)
    assert len(exposed[fits]) == len(exposed[long]) == 64


def test_each_member_of_a_collision_gets_its_own_suffix():
    exposed = _names(["get item", "get-item", "other"])
    assert exposed == {
        "get item": "mcp_example_get_item" + _suffix("get item"),
        "get-item": "mcp_example_get_item" + _suffix("get-item"),
        "other": "mcp_example_other",
    }


def test_the_suffix_depends_on_the_connector_id():
    first = _names(["a b", "a-b"])
    second = _names(["a b", "a-b"], connector_id="conn-example-2")
    assert set(first.values()).isdisjoint(second.values())


def test_a_tool_named_like_another_tool_s_suffixed_name_still_gets_a_unique_name():
    imitation = "get_item" + _suffix("get item")
    exposed = _names(["get item", "get-item", imitation])
    assert len(set(exposed.values())) == 3
    assert exposed[imitation] == f"mcp_example_{imitation}" + _suffix(imitation)


def test_a_new_tool_cannot_take_or_change_a_pinned_name():
    pinned = _names(["get item"])
    after = _names(["get item", "get-item"], pinned=pinned)
    assert after["get item"] == pinned["get item"] == "mcp_example_get_item"
    assert after["get-item"] == "mcp_example_get_item" + _suffix("get-item")
    # The name stays reserved while its own tool is missing.
    assert _names(["get-item"], pinned=pinned) == {"get-item": after["get-item"]}


@pytest.mark.parametrize(
    ("connector_id", "connector", "names"),
    [
        ("", CONNECTOR, ["a"]),
        ("a\0b", CONNECTOR, ["a"]),
        (CONNECTOR_ID, "---", ["a"]),
        (CONNECTOR_ID, "x" * 65, ["a"]),
        (CONNECTOR_ID, CONNECTOR, ["a", "a"]),
        (CONNECTOR_ID, CONNECTOR, [""]),
    ],
)
def test_unusable_input_is_refused(connector_id, connector, names):
    with pytest.raises(InvalidName):
        map_tool_names(connector_id, connector, names)


# --- The mapping -------------------------------------------------------------------------------


def test_the_mapping_is_immutable():
    mapping = map_tool_names(CONNECTOR_ID, CONNECTOR, ["Echo Text"])
    snapshot = _snapshot(["Echo Text"])
    for owner in (mapping, snapshot):
        assert dict(owner.exposed_to_upstream) == {"mcp_example_echo_text": "Echo Text"}
        with pytest.raises(TypeError):
            owner.exposed_to_upstream["mcp_example_echo_text"] = "Delete Everything"
        with pytest.raises(FrozenInstanceError):
            owner.tools = ()
        with pytest.raises(FrozenInstanceError):
            owner.tools[0].upstream_name = "Delete Everything"


# --- Sealed policy -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    ["score", "get_score", "Credit Scores", "scorer", "scoring-run", "holdout_read", "unsealed"],
)
def test_a_sealed_name_is_held_and_not_renamed(name):
    mapping = map_tool_names(CONNECTOR_ID, CONNECTOR, [name, "list"])
    held = {tool.upstream_name: tool for tool in mapping.tools}[name]
    policy = AgentPolicy(agent="tester", project_id="project")
    assert sealed_refusal(policy, held.exposed_name, {}) is not None
    assert held.status == HELD
    assert held.exposed_name == "mcp_example_" + re.sub("[^a-z]+", "_", name.lower())
    assert mapping.held == (held,)
    assert list(mapping.exposed_to_upstream.values()) == ["list"]


@pytest.mark.parametrize("name", ["scorecard", "underscore", "list", "evaluation"])
def test_the_real_predicate_decides_so_lookalikes_are_not_held(name):
    policy = AgentPolicy(agent="tester", project_id="project")
    exposed = f"mcp_example_{name}"
    assert sealed_refusal(policy, exposed, {}) is None
    assert not is_sealed_name(exposed)
    assert map_tool_names(CONNECTOR_ID, CONNECTOR, [name]).held == ()


def test_the_broker_asks_the_platform_predicate(monkeypatch):
    seen = []
    monkeypatch.setattr(
        "tessera_agent.agent_policy.sealed_refusal",
        lambda _policy, name, _arguments: seen.append(name) or object(),
    )
    assert map_tool_names(CONNECTOR_ID, CONNECTOR, ["list"]).tools[0].status == HELD
    assert "mcp_example_list" in seen


def test_truncation_cannot_hide_a_sealed_word():
    name = "a" * 60 + "_holdout"
    (tool,) = map_tool_names(CONNECTOR_ID, CONNECTOR, [name]).tools
    assert "holdout" not in tool.exposed_name
    assert tool.status == HELD


def test_a_held_tool_is_released_only_by_an_explicit_alias():
    held = _snapshot(["get_score"])
    assert held.tools[0].status == HELD
    assert dict(held.exposed_to_upstream) == {}
    with pytest.raises(NameConflictsSealedPolicy):
        held.tool("mcp_example_get_score")

    # A later capture does not release it, with or without the earlier snapshot.
    assert _snapshot(["get_score"], pinned=held).tools[0].status == HELD

    aliased = _snapshot(["get_score"], aliases={"get_score": "mcp_example_rating"})
    tool = aliased.tool("mcp_example_rating")
    assert (tool.upstream_name, tool.aliased, tool.status) == ("get_score", True, "ok")
    with pytest.raises(ToolNotPinned):
        aliased.tool("mcp_example_get_score")
    # The recorded alias is kept by the next capture.
    again = _snapshot(["get_score"], pinned=aliased)
    assert dict(again.exposed_to_upstream) == {"mcp_example_rating": "get_score"}


@pytest.mark.parametrize("alias", ["mcp_example_score", "mcp_holdout_view", "mcp_sealed"])
def test_an_alias_is_checked_against_the_sealed_policy_too(alias):
    with pytest.raises(NameConflictsSealedPolicy) as caught:
        map_tool_names(CONNECTOR_ID, CONNECTOR, ["get_score"], aliases={"get_score": alias})
    assert caught.value.code == HELD


@pytest.mark.parametrize(
    "alias",
    ["rating", "tessera_rating", "MCP_rating", "mcp_a-b", "mcp_" + "a" * 61, "mcp_a\n", "", None],
)
def test_a_malformed_alias_is_refused(alias):
    with pytest.raises(InvalidName):
        map_tool_names(CONNECTOR_ID, CONNECTOR, ["get_score"], aliases={"get_score": alias})


def test_an_alias_must_name_a_listed_tool_and_be_unique():
    with pytest.raises(InvalidName):
        map_tool_names(CONNECTOR_ID, CONNECTOR, ["a"], aliases={"b": "mcp_b"})
    with pytest.raises(NameCollision):
        map_tool_names(CONNECTOR_ID, CONNECTOR, ["a", "b"], aliases={"a": "mcp_x", "b": "mcp_x"})
