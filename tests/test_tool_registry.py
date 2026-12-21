"""The agent tool registry (ADR 0201): manifest shape, platform manifest, digests, toolsets."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from tessera_control.api import create_app
from tessera_control.store import initialize_state
from tessera_control.tool_registry import (
    RunToolset,
    ToolForbidden,
    ToolRefused,
    ToolRegistry,
    build_platform_manifest,
    catalog_digest,
    load_module_manifest,
    platform_registry,
    served_routes,
)
from tessera_control.tool_registry_mcp_table import MCP_TOOLS
from tessera_control.tool_registry_models import ManifestDocument, ManifestEntry

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
SAMPLE = FIXTURES / "module_tool_manifest_sample.json"
SAMPLE_SOURCE = FIXTURES / "module_tool_manifest_sample.source.json"
SCHEMA = ROOT / "src" / "tessera_control" / "tool_manifest_schema.json"


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    state = tmp_path_factory.mktemp("registry") / "state"
    initialize_state(state)
    return create_app(state)


@pytest.fixture(scope="module")
def manifest(app):
    return build_platform_manifest(app)


@pytest.fixture(scope="module")
def registry(app):
    return platform_registry(app)


def _entry(**overrides):
    base = {
        "name": "tessera_sample_read",
        "method": "GET",
        "path": "/sample/{sample_id}",
        "permission": "read",
        "input_schema": {"type": "object"},
        "mutates": False,
        "idempotent": True,
        "idempotency_key_required": False,
        "refusal_codes": ["forbidden", "not_found"],
    }
    return {**base, **overrides}


def _schema_errors(document):
    jsonschema = pytest.importorskip("jsonschema")
    validator = jsonschema.Draft202012Validator(json.loads(SCHEMA.read_text()))
    return list(validator.iter_errors(document))


# -- the manifest shape -----------------------------------------------------------------------


def test_the_module_manifest_shape_validates_unchanged():
    raw = SAMPLE.read_bytes()
    document = json.loads(raw)
    source = json.loads(SAMPLE_SOURCE.read_text())
    assert len(source["source_sha256"]) == 64
    assert sum(source["source_permission_counts"].values()) == source["source_tool_count"]
    parsed = ManifestDocument.model_validate(document)
    assert _schema_errors(document) == []
    # Unchanged: every field of every vendored entry survives validation as written.
    for original, entry in zip(document["tools"], parsed.tools, strict=True):
        dumped = entry.model_dump(mode="json")
        for key, value in original.items():
            assert dumped[key] == (sorted(value) if key == "refusal_codes" else value), key
        assert entry.module == document["module"]
    tiers = {entry.permission for entry in parsed.tools}
    assert tiers == {"read", "propose", "decide_delegated", "owner"}
    for entry in parsed.tools:
        if entry.permission == "owner":
            assert entry.loop_callable is False and entry.mcp_scope is None
        if entry.permission == "decide_delegated":
            assert entry.subtask_inheritable is False


V2_FIELDS = (
    "module",
    "preview_commit",
    "as_of_cursor",
    "cost_class",
    "data_class_out",
    "subtask_inheritable",
    "available",
)


def test_the_version_1_shape_still_validates():
    document = json.loads(SAMPLE.read_text())
    v1 = {
        "manifest_version": 1,
        "refusal_shape": document["refusal_shape"],
        "permissions": document["permissions"],
        "tools": [
            {key: value for key, value in tool.items() if key not in V2_FIELDS}
            for tool in document["tools"]
        ],
        "$defs": document["$defs"],
    }
    parsed = ManifestDocument.model_validate(v1)
    assert _schema_errors(v1) == []
    assert all(entry.preview_commit is False for entry in parsed.tools)
    assert all(entry.as_of_cursor == "none" for entry in parsed.tools)


@pytest.mark.skipif(
    not os.environ.get("TESSERA_MODULE_MANIFEST"), reason="no full module manifest named"
)
def test_a_full_module_manifest_validates_when_one_is_named():
    path = Path(os.environ["TESSERA_MODULE_MANIFEST"])
    document = json.loads(path.read_text())
    ManifestDocument.model_validate(document)
    assert _schema_errors(document) == []


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"permission": "admin"}, "permission"),
        ({"permission": "owner", "loop_callable": True}, "never loop_callable"),
        ({"permission": "owner", "mcp_scope": "campaign:read"}, "agent scope"),
        ({"mutates": True}, "cannot mutate"),
        (
            {"permission": "propose", "mutates": True, "loop_callable": True, "method": "POST"},
            "idempotency key",
        ),
        ({"preview_commit": True}, "preview_commit"),
        ({"unknown_field": 1}, "Extra inputs"),
        ({"name": "Bad Name"}, "tool name"),
        (
            {
                "name": "tessera_approve_everything",
                "permission": "propose",
                "loop_callable": True,
            },
            "approval",
        ),
        (
            {"permission": "decide_delegated", "subtask_inheritable": True},
            "subtask_inheritable",
        ),
    ],
)
def test_entries_that_break_a_rule_are_refused(overrides, message):
    with pytest.raises(ValidationError, match=message):
        ManifestEntry.model_validate(_entry(**overrides))
    # The approval-name rule is the registry's own; the JSON Schema states the structural rules.
    if "unknown_field" not in overrides and "name" not in overrides:
        document = {"manifest_version": 2, "tools": [_entry(**overrides)]}
        if overrides.get("permission") != "admin":
            assert _schema_errors(document), overrides


def test_defaults_and_the_boolean_cursor_form():
    entry = ManifestEntry.model_validate(_entry(as_of_cursor=True))
    assert entry.as_of_cursor == "accepts_and_echoes"
    assert ManifestEntry.model_validate(_entry(as_of_cursor=False)).as_of_cursor == "none"
    plain = ManifestEntry.model_validate(_entry())
    assert plain.loop_callable is False
    assert plain.preview_commit is False
    assert plain.data_class_out == "private_derived"
    delegated = ManifestEntry.model_validate(
        _entry(permission="decide_delegated", method="POST", mutates=True)
    )
    assert delegated.subtask_inheritable is False


# -- the platform manifest --------------------------------------------------------------------


def test_every_route_and_mcp_tool_has_an_entry(app, manifest):
    ManifestDocument.model_validate(manifest)
    by_route = {(entry["method"], entry["path"]) for entry in manifest["tools"]}
    for method, path, route in served_routes(app):
        if route.endpoint.__module__.endswith(".agent_tools_api"):
            continue  # the registry's own transport routes carry calls; they are not tools
        assert (method, path) in by_route, (method, path)
    by_name = {entry["name"]: entry for entry in manifest["tools"]}
    for name, decl in MCP_TOOLS.items():
        entry = by_name[name]
        assert entry["mcp_tool"] == name
        expected_scope = None if decl.permission == "owner" else decl.scope
        assert entry["mcp_scope"] == expected_scope
        assert entry["permission"] == decl.permission


def test_owner_entries_are_never_offered_to_a_run(registry):
    owners = [spec for spec in registry.specs().values() if spec.entry.permission == "owner"]
    assert len(owners) > 100
    for spec in owners:
        assert spec.entry.loop_callable is False
        assert spec.entry.mcp_scope is None
        with pytest.raises(ToolForbidden) as refused:
            RunToolset.build(registry, [spec.entry.name])
        assert refused.value.code == "owner_only"


def test_no_approval_is_loop_callable_unless_it_is_a_delegated_decision(registry):
    # Mirrors the MCP "no approve tool" guards (campaign, submission and code review tools).
    for spec in registry.specs().values():
        entry = spec.entry
        if any("approve" in text for text in (entry.name, *entry.aliases)) and entry.loop_callable:
            assert entry.permission == "decide_delegated", entry.name
    approve = registry.spec("tessera_approve_campaign").entry
    assert approve.permission == "owner" and not approve.loop_callable
    delegated = registry.spec("tessera_delegated_approve_campaign").entry
    assert delegated.permission == "decide_delegated" and delegated.loop_callable


def test_contract_flags_on_the_reference_tools(registry):
    submit = registry.spec("tessera_submit_campaign").entry
    assert submit.preview_commit and submit.mutates and submit.idempotency_key_required
    assert {"preview_required", "preview_stale", "budget_exceeded"} <= set(submit.refusal_codes)
    status = registry.spec("tessera_get_campaign").entry
    assert status.as_of_cursor == "accepts_and_echoes"
    assert "cursor_unavailable" in status.refusal_codes
    assert registry.spec("tessera_list_campaigns").entry.as_of_cursor == "none"
    note = registry.spec("write_note")
    assert note.entry.preview_commit and note.entry.available is False  # no note store mounted
    for name in ("write_memory", "spawn_subtask", "ask_owner", "stop"):
        assert registry.spec(name).entry.available is False
    # Program-document reads are declared, but this control plane serves no such routes.
    assert registry.spec("tessera_read_program_document").entry.available is False


def test_the_platform_manifest_is_byte_stable(app, manifest):
    again = build_platform_manifest(app)
    assert json.dumps(again, sort_keys=True) == json.dumps(manifest, sort_keys=True)


_DIGEST_SCRIPT = """
import json, sys, tempfile, pathlib
from tessera_control.api import create_app
from tessera_control.store import initialize_state
from tessera_control.tool_registry import platform_registry
state = pathlib.Path(tempfile.mkdtemp()) / "state"
initialize_state(state)
registry = platform_registry(create_app(state))
names = json.loads(sys.argv[1])
print(registry.catalog_digest(names))
"""


def test_the_catalog_digest_is_stable_across_processes(registry):
    names = ["tessera_get_campaign", "tessera_submit_campaign", "write_note", "stop"]
    here = registry.catalog_digest(names)
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    out = subprocess.run(
        [sys.executable, "-c", _DIGEST_SCRIPT, json.dumps(names)],
        capture_output=True,
        text=True,
        env=env,
        timeout=240,
        check=True,
    )
    assert out.stdout.strip() == here


def test_the_digest_changes_when_behaviour_changes(registry):
    spec = registry.spec("tessera_get_campaign")
    base = catalog_digest([spec])
    assert catalog_digest([spec.entry]) == base
    widened = spec.entry.model_copy(update={"permission": "propose"})
    assert catalog_digest([widened]) != base
    reschema = spec.entry.model_copy(update={"input_schema": {"type": "object", "x": 1}})
    assert catalog_digest([reschema]) != base
    reworded = spec.entry.model_copy(update={"side_effects": "prose only"})
    assert catalog_digest([reworded]) == base  # prose for people is not behaviour
    expected = hashlib.sha256(
        json.dumps(
            [{"name": spec.entry.name, "spec_sha256": spec.spec_sha256}],
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
    ).hexdigest()
    assert base == expected


# -- module manifests -------------------------------------------------------------------------


def test_a_module_manifest_merges_and_its_unserved_entries_are_unavailable(app):
    registry = platform_registry(app)
    document = load_module_manifest(SAMPLE, registry)
    for entry in document.tools:
        spec = registry.spec(entry.name)
        assert spec.entry.module == document.module
        assert spec.entry.available is False  # no module route is mounted on this platform
        if entry.loop_callable:
            with pytest.raises(ToolRefused) as refused:
                RunToolset.build(registry, [entry.name])
            assert refused.value.code == "tool_unavailable"
    with pytest.raises(ValueError, match="already registered"):
        load_module_manifest(SAMPLE, registry)
    clash = {
        "manifest_version": 2,
        "module": "other",
        "tools": [_entry(name="tessera_get_campaign")],
    }
    with pytest.raises(ValueError, match="already registered"):
        load_module_manifest(clash, registry)


def test_a_module_entry_served_by_a_handler_becomes_available():
    registry = ToolRegistry()
    entry = _entry(name="module_lookup", loop_callable=True)
    registry.register_manifest(
        {"manifest_version": 2, "module": "m", "tools": [entry]},
        handlers={"module_lookup": lambda call, principal: None},
    )
    assert registry.spec("module_lookup").entry.available is True
    RunToolset.build(registry, ["module_lookup"])


# -- run toolsets -----------------------------------------------------------------------------


def _small_registry(**changes):
    registry = ToolRegistry([("GET", "/a"), ("GET", "/b"), ("POST", "/c"), ("POST", "/d")])
    tools = [
        _entry(name="tool_read_a", path="/a", loop_callable=True),
        _entry(name="tool_read_b", path="/b", loop_callable=True, **changes),
        _entry(name="tool_hidden", path="/b"),
        _entry(
            name="tool_decide",
            method="POST",
            path="/c",
            permission="decide_delegated",
            mutates=True,
            idempotency_key_required=True,
            loop_callable=True,
        ),
        _entry(name="tool_owner", method="POST", path="/d", permission="owner", mutates=True),
        _entry(name="tool_unserved", path="/nowhere", loop_callable=True),
    ]
    registry.register_manifest({"manifest_version": 2, "module": "t", "tools": tools})
    return registry


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("tool_missing", "tool_not_allowed"),
        ("tool_hidden", "tool_not_allowed"),
        ("tool_owner", "owner_only"),
        ("tool_unserved", "tool_unavailable"),
    ],
)
def test_a_toolset_refuses_what_a_run_may_not_hold(name, code):
    with pytest.raises((ToolRefused, ToolForbidden)) as refused:
        RunToolset.build(_small_registry(), ["tool_read_a", name])
    assert refused.value.code == code


def test_a_toolset_is_deny_by_default_and_a_child_only_narrows():
    registry = _small_registry()
    parent = RunToolset.build(registry, ["tool_read_a", "tool_read_b", "tool_decide"])
    assert parent.resolve("tool_read_a").entry.name == "tool_read_a"
    with pytest.raises(ToolRefused) as refused:
        parent.resolve("tool_hidden")
    assert refused.value.code == "tool_not_allowed"
    child = parent.narrow(["tool_read_a"])
    assert child.names == {"tool_read_a"} and child.parent_digest == parent.catalog_digest
    for wider in (["tool_read_a", "tool_owner"], ["tool_unserved"], ["tool_decide"]):
        with pytest.raises(ToolRefused) as refused:
            parent.narrow(wider)
        assert refused.value.code == "tool_not_allowed"
    with pytest.raises(ToolRefused):
        child.narrow(["tool_read_b"])  # a grandchild cannot regain what the child lacks


def test_a_changed_catalog_refuses_a_pinned_run():
    names = ["tool_read_a", "tool_read_b"]
    registry = _small_registry()
    pinned = registry.pin(names)
    assert registry.resolve(pinned, names, "tool_read_a").entry.name == "tool_read_a"
    toolset = RunToolset.build(registry, names, pinned_digest=pinned)
    toolset.verify(registry)
    changed = _small_registry(input_schema={"type": "object", "required": ["x"]})
    with pytest.raises(ToolRefused) as refused:
        toolset.verify(changed)
    assert refused.value.code == "catalog_digest_mismatch"
    with pytest.raises(ToolRefused) as refused:
        RunToolset.build(changed, names, pinned_digest=pinned)
    assert refused.value.code == "catalog_digest_mismatch"
    with pytest.raises(ToolRefused) as refused:
        changed.resolve(pinned, names, "tool_read_a")
    assert refused.value.code == "catalog_digest_mismatch"


def test_every_loop_callable_and_template_tool_has_a_mounted_handler(app, registry):
    """Each name in LOOP_CALLABLE_TOOLS, and each tool a shipped agent template names, is served
    by the standard control-plane app (or is a loop-only entry the loop runtime mounts), so
    ``check_toolset`` never fails with "has no mounted handler"."""
    from tessera_control.tool_registry_platform import LOOP_CALLABLE_TOOLS, LOOP_ONLY_ENTRIES

    loop_only = {entry["name"] for entry in LOOP_ONLY_ENTRIES}
    unmounted = sorted(
        name
        for name in LOOP_CALLABLE_TOOLS - loop_only
        if name not in registry.names() or not registry.spec(name).entry.available
    )
    assert unmounted == []
    for name in LOOP_CALLABLE_TOOLS - loop_only:
        assert registry.spec(name).entry.loop_callable, name

    templates = sorted((ROOT / "deploy/remote-agent-platform/agents").glob("*.json"))
    profiles = [p for p in templates if not p.name.endswith(".policy.json")]
    assert profiles
    for path in profiles:
        tools = json.loads(path.read_text()).get("tools", [])
        remote = [name for name in tools if name not in loop_only]
        assert not [n for n in remote if not registry.spec(n).entry.available], path.name
        # check_toolset's local step: refuses unmounted or non-loop-callable tools.
        RunToolset.build(registry, remote)
