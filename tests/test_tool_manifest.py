"""the agent-loop tool manifest matches the registered MCP tools and API routes."""

from __future__ import annotations

import asyncio
import importlib
import json
import re
from types import SimpleNamespace

import pytest
from mcp.server.fastmcp import FastMCP

from tessera_mcp import tool_manifest as tm
from tessera_mcp.client import ControlClient

SCOPE_PERMISSION = {"read": "read", "propose": "propose", "decide_delegated": "decide_delegated"}


def _data_installed() -> bool:
    try:
        importlib.import_module("tessera_control.research_data_api")
    except ImportError:
        return False
    return True


@pytest.fixture(scope="module")
def manifest():
    return tm.build_manifest()


def test_every_route_declares_a_permission_and_no_declared_operation_is_stale():
    registered = set(tm.registered_routes())
    assert registered <= set(tm.OPERATIONS), registered - set(tm.OPERATIONS)
    missing = set(tm.OPERATIONS) - registered
    if _data_installed():
        assert missing == set()
    else:
        assert {path.split("/")[1] for _, path in missing} == {"data"}


def test_every_mcp_tool_is_mapped_to_a_registered_route_with_a_matching_permission():
    tools = tm.registered_mcp_tools()
    routes = tm.registered_routes()
    assert set(tools) <= set(tm.TOOL_ROUTES), set(tools) - set(tm.TOOL_ROUTES)
    recording_reads = set()
    for name, operation in tm.TOOL_ROUTES.items():
        if name not in tools:
            assert operation[1].startswith("/data/") and not _data_installed()
            continue
        assert operation in routes, name
        permission = tm.OPERATIONS[operation]
        assert permission != "owner", f"{name} reaches an owner-only route"
        assert SCOPE_PERMISSION[tools[name]["scope"].split(":", 1)[1]] == permission, name
        # A read-class tool is marked read-only unless its route declares a side effect; then it
        # must be marked neither read-only nor idempotent (ADR 0344).
        disclosed = operation in tm.SIDE_EFFECTS
        assert tools[name]["read_only_hint"] is (permission == "read" and not disclosed), name
        if permission == "read" and disclosed:
            assert tools[name]["idempotent_hint"] is False, name
            recording_reads.add(name)
    # Reviewed: a new read-class tool that records something has to be added here.
    assert recording_reads == {"tessera_attempt_score_compute"}


class _Recorder(ControlClient):
    def __init__(self):
        super().__init__(SimpleNamespace(project_id="p", default_project_id="p"))
        self.calls: list[tuple[str, str]] = []

    async def _request(self, method, path, **_kwargs):
        self.calls.append((method, path.split("?", 1)[0]))
        return {}


def _dummy(schema):
    kind = schema.get("type") or next(
        (item.get("type") for item in schema.get("anyOf", []) if item.get("type") != "null"),
        "string",
    )
    return {"integer": 1, "number": 1.0, "boolean": False, "object": {}, "array": []}.get(kind, "x")


def _pattern(path: str) -> re.Pattern[str]:
    return re.compile("^" + re.sub(r"\{[^}]+\}", "[^/]+", path) + "$")


def test_each_mcp_tool_calls_exactly_the_route_the_manifest_names():
    async def run():
        seen = {}
        for name, (_scopes, register_name) in tm.MCP_MODULES.items():
            try:
                module = importlib.import_module(name)
            except ImportError:
                continue
            client = _Recorder()
            server = FastMCP("manifest-test")
            getattr(module, register_name)(server, client)
            for tool in await server.list_tools():
                schema = tool.inputSchema
                arguments = {
                    key: _dummy(value)
                    for key, value in schema.get("properties", {}).items()
                    if key in schema.get("required", [])
                }
                client.calls.clear()
                try:
                    await server.call_tool(tool.name, arguments)
                except Exception:  # noqa: BLE001 - the recorded call is what matters
                    pass
                seen[tool.name] = list(client.calls)
        return seen

    for name, calls in asyncio.run(run()).items():
        method, path = tm.TOOL_ROUTES[name]
        assert calls, name
        for called_method, called_path in calls:
            assert called_method == method, name
            assert _pattern(path).match(tm.canonical_path(called_path)), (name, called_path)


def test_manifest_entries_are_complete_and_deterministic(manifest):
    assert manifest == tm.build_manifest()
    json.dumps(manifest)
    entries = manifest["tools"]
    assert {(e["method"], e["path"]) for e in entries} == set(tm.registered_routes())
    assert len({e["name"] for e in entries}) == len(entries)
    for entry in entries:
        key = (entry["method"], entry["path"])
        assert entry["permission"] == tm.OPERATIONS[key]
        assert entry["loop_callable"] is (entry["permission"] != "owner")
        if entry["permission"] == "read" or entry["method"] == "GET":
            assert entry["mutates"] is False and entry["idempotent"] is True, key
        else:
            assert entry["mutates"] is True, key
            assert entry["idempotency_key_required"] is True, key
        assert {"forbidden", "invalid_request"} <= set(entry["refusal_codes"])
        output = entry["output_schema"]
        refs = [output["$ref"]] if "$ref" in output else [item["$ref"] for item in output["anyOf"]]
        for ref in refs:
            assert ref.startswith("#/$defs/") and ref.rsplit("/", 1)[1] in manifest["$defs"], key


def _entry(manifest, method, path):
    return next(e for e in manifest["tools"] if (e["method"], e["path"]) == (method, path))


def test_follow_up_tools_have_their_permissions_and_codes(manifest):
    preview = _entry(manifest, "GET", "/experiments/versions/{version_id}/lock-preview")
    commit = _entry(manifest, "POST", "/experiments/versions/{version_id}/lock-commit")
    compute = _entry(manifest, "POST", "/attempt-programs/{program_id}/scores/compute")
    record = _entry(manifest, "POST", "/attempt-programs/{program_id}/scores")
    assert (preview["permission"], preview["mcp_tool"]) == (
        "read",
        "tessera_experiment_lock_preview",
    )
    assert (commit["permission"], commit["mcp_tool"]) == (
        "propose",
        "tessera_experiment_lock_commit",
    )
    assert {"preview_stale", "lock_escalated", "outside_delegation"} <= set(commit["refusal_codes"])
    assert compute["permission"] == "read" and compute["mutates"] is False
    assert compute["mcp_tool"] == "tessera_attempt_score_compute"
    # ADR 0344: read class, but a gate compute is recorded, so a retry is a second look.
    assert compute["side_effects"] == (
        "a gate compute appends one compute record; a retry is a second look"
    )
    assert {"score_prerequisite_missing", "score_prerequisite_failed"} <= set(
        compute["refusal_codes"]
    )
    assert {"score_prerequisite_missing", "score_prerequisite_failed"} <= set(
        record["refusal_codes"]
    )
    computes = _entry(manifest, "GET", "/attempt-programs/{program_id}/score-computes")
    assert (computes["permission"], computes["mcp_tool"]) == (
        "read",
        "tessera_attempt_score_computes_list",
    )
    assert computes["mutates"] is False
    # This module manifest marks every non-owner route loop_callable (checked above); the agent
    # loop's own gate is the platform LOOP_CALLABLE_TOOLS, which names no ledger tool.
    from tessera_control.tool_registry_platform import LOOP_CALLABLE_TOOLS

    assert "tessera_attempt_score_computes_list" not in LOOP_CALLABLE_TOOLS
    # The platform manifest (the catalog the agent host loads) discloses the same text, and
    # only for this tool; the committed copy matches (regenerated with the CLI).
    from pathlib import Path

    from tessera_control.tool_registry import MCP_SIDE_EFFECTS

    assert dict(MCP_SIDE_EFFECTS) == {
        compute["mcp_tool"]: tm.SIDE_EFFECTS[("POST", compute["path"])]
    }
    committed = json.loads(
        (Path(__file__).parents[1] / "docs/agent-tools/platform-agent-manifest.json").read_text()
    )
    (platform,) = [t for t in committed["tools"] if t["name"] == compute["mcp_tool"]]
    assert platform["side_effects"] == compute["side_effects"]
    assert record["permission"] == "propose" and "score_result_changed" in record["refusal_codes"]
    assert _entry(manifest, "POST", "/experiments/versions/{version_id}/lock")["permission"] == (
        "owner"
    )
    proposals = "/attempt-programs/{program_id}/enrollment-proposals"
    assert _entry(manifest, "GET", proposals)["mcp_tool"] == (
        "tessera_attempt_enrollment_proposals_list"
    )
    assert _entry(manifest, "GET", proposals + "/{proposal_id}")["mcp_tool"] == (
        "tessera_attempt_enrollment_proposal_get"
    )
    # A delegated route's plain conflicts are listed; its response field names are not codes.
    delegated = _entry(manifest, "POST", "/modules/proposals/{proposal_id}/delegated-decision")
    assert {"outside_delegation", "proposal_not_pending"} <= set(delegated["refusal_codes"])
    assert "reasons" not in delegated["refusal_codes"]
    # The fold-cut builder (ADR 0342): propose, a dry run and a pinned read, none loop-callable.
    fold_codes = {
        "connector_unknown",
        "connector_broken",
        "plan_unresolvable",
        "scoring_terms_not_enforced",
        "plan_terms_not_enforced",
        "fold_cut_lock_not_policy_fold",
        "fold_cut_sessions_mismatch",
        "fold_cut_sessions_unpinned",
        "fold_cut_reaches_sealed_window",
        "fold_cut_sealed_incomplete",
        "fold_cut_pre_test_reaches_test",
        "not_found",
    }
    fold = _entry(manifest, "POST", "/data/fold-cuts")
    assert (fold["permission"], fold["mcp_tool"]) == ("propose", "tessera_data_propose_fold_cuts")
    assert fold_codes <= set(fold["refusal_codes"])
    plan = _entry(manifest, "POST", "/data/fold-cuts/plan")
    assert (plan["permission"], plan["mcp_tool"]) == ("read", "tessera_data_plan_fold_cuts")
    assert fold_codes <= set(plan["refusal_codes"])
    read = _entry(manifest, "GET", "/data/fold-cuts/{plan_digest}")
    assert (read["permission"], read["mcp_tool"]) == ("read", "tessera_data_fold_cuts")
    assert {"cursor_moved", "not_found"} <= set(read["refusal_codes"])
    assert "fold_cut_last_key_missing" not in fold["refusal_codes"]  # a read check, not a code


def test_pinned_reads_take_and_document_as_of_cursor(manifest):
    pinned = ("/experiments", "/attempt-programs", "/data/")
    for entry in manifest["tools"]:
        if entry["method"] != "GET" or not entry["path"].startswith(pinned):
            continue
        if entry["path"].endswith("/lock-preview"):
            continue  # pinned by its preview_digest instead
        key = entry["path"]
        assert "as_of_cursor" in entry["input_schema"]["properties"], key
        assert "cursor_moved" in entry["refusal_codes"], key
        if entry["mcp_tool"] is not None:
            assert "as_of_cursor" in entry["mcp_input_schema"]["properties"], key


# The platform registry's v2 ManifestEntry schema (agent-tool-registry-interface-1126 §2),
# vendored as data: the shape and its allOf invariants.
_STR_OR_NULL = {"type": ["string", "null"]}
V2_ENTRY_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "required": [
        "name",
        "method",
        "path",
        "permission",
        "loop_callable",
        "input_schema",
        "mutates",
        "idempotent",
        "idempotency_key_required",
        "refusal_codes",
    ],
    "properties": {
        "name": {"type": "string", "pattern": "^[a-z][a-z0-9_]{2,63}$"},
        "method": {"enum": ["GET", "POST", "PUT", "PATCH", "DELETE"]},
        "path": {"type": "string"},
        "aliases": {"type": "array", "items": {"type": "string"}},
        "permission": {"enum": ["read", "propose", "decide_delegated", "owner"]},
        "loop_callable": {"type": "boolean"},
        "mcp_tool": _STR_OR_NULL,
        "mcp_scope": _STR_OR_NULL,
        "mcp_input_schema": {"type": ["object", "null"]},
        "input_schema": {"type": "object"},
        "output_schema": {"type": ["object", "null"]},
        "mutates": {"type": "boolean"},
        "idempotent": {"type": "boolean"},
        "idempotency_key_required": {"type": "boolean"},
        "refusal_codes": {
            "type": "array",
            "items": {"type": "string", "pattern": "^[a-z][a-z0-9_]{2,63}$"},
        },
        "side_effects": _STR_OR_NULL,
        "preview_commit": {"type": "boolean"},
        "as_of_cursor": {"enum": ["none", "accepts", "accepts_and_echoes"]},
        "cost_class": {"enum": ["free", "metered_compute", "metered_model", "metered_provider"]},
        "data_class_out": {"enum": ["public", "private_derived", "private", "sealed", "mixed"]},
        "subtask_inheritable": {"type": "boolean"},
    },
    "allOf": [
        {
            "if": {"properties": {"permission": {"const": "owner"}}},
            "then": {"properties": {"loop_callable": {"const": False}}},
        },
        {
            "if": {"properties": {"mutates": {"const": True}}},
            "then": {"properties": {"idempotency_key_required": {"const": True}}},
        },
        {
            "if": {"properties": {"permission": {"const": "read"}}},
            "then": {"properties": {"mutates": {"const": False}}},
        },
        {
            "if": {"properties": {"permission": {"const": "decide_delegated"}}},
            "then": {"properties": {"subtask_inheritable": {"const": False}}},
        },
    ],
}
V2_FIELDS = (
    "preview_commit",
    "as_of_cursor",
    "cost_class",
    "data_class_out",
    "subtask_inheritable",
)
# Loop-callable reads not pinned yet (v2 wants accepts_and_echoes; the registry admits them
# with a warning). Shrink this set as they gain as_of_cursor; never grow it silently.
UNPINNED_READS = {
    ("GET", "/modules"),
    ("GET", "/modules/proposals"),
    ("GET", "/modules/proposals/{proposal_id}"),
    ("GET", "/modules/{module_id}"),
    ("GET", "/experiments/versions/{version_id}/lock-preview"),
    ("POST", "/experiments/{experiment_id}/judge"),
    ("POST", "/experiments/bindings/check"),
    ("POST", "/attempt-programs/{program_id}/scores/compute"),
    ("POST", "/data/availability-check"),
    ("POST", "/data/fold-cuts/plan"),  # a dry run, like availability-check
    ("GET", "/projects/{project_id}/plan-seals"),
    ("GET", "/gate-evidence/split-locks/{lock_id}"),
    ("GET", "/gate-evidence/experiment-attempts/{attempt_id}/split-binding"),
    ("POST", "/experiments/validate"),
    ("GET", "/experiment-schema"),
}


def test_manifest_is_v2_and_every_entry_satisfies_the_registry_schema(manifest):
    import jsonschema

    assert manifest["manifest_version"] == 2
    assert manifest["module"] == "tessera.research"
    assert re.fullmatch(r"\d+\.\d+\.\d+", manifest["module_version"])
    assert {"manifest_version", "module", "module_version", "tools", "$defs"} <= set(manifest)
    validator = jsonschema.Draft202012Validator(V2_ENTRY_SCHEMA)
    for entry in manifest["tools"]:
        errors = sorted(validator.iter_errors(entry), key=str)
        assert not errors, (entry["name"], [e.message for e in errors])
        assert set(V2_FIELDS) <= set(entry), entry["name"]
        assert "idempotency_key_required" in entry


def test_v2_fields_carry_the_modules_meaning(manifest):
    entries = {(e["method"], e["path"]): e for e in manifest["tools"]}
    preview_commits = {key for key, e in entries.items() if e["preview_commit"]}
    assert preview_commits == {("POST", "/experiments/versions/{version_id}/lock-commit")}
    for key in preview_commits:
        assert "preview_stale" in entries[key]["refusal_codes"]
        body = entries[key]["input_schema"]["properties"]["body"]["$ref"].rsplit("/", 1)[1]
        assert "preview_digest" in manifest["$defs"][body]["required"]
    paid = {key: e["cost_class"] for key, e in entries.items() if e["cost_class"] != "free"}
    assert paid == {
        ("POST", "/data/ingests/{request_id}/run"): "metered_provider",
        ("POST", "/data/connectors/{connector_id}/validate"): "metered_provider",
    } or (not _data_installed() and paid == {})
    for key, entry in entries.items():
        assert entry["subtask_inheritable"] is (entry["permission"] in ("read", "propose"))
        pinned = "as_of_cursor" in entry["input_schema"].get("properties", {})
        assert entry["as_of_cursor"] == ("accepts_and_echoes" if pinned else "none"), key
    unpinned = {
        key
        for key, e in entries.items()
        if e["loop_callable"] and e["permission"] == "read" and e["as_of_cursor"] == "none"
    }
    expected = (
        UNPINNED_READS
        if _data_installed()
        else {key for key in UNPINNED_READS if not key[1].startswith("/data/")}
    )
    assert unpinned == expected


def test_refusal_codes_reuse_reserved_names_only_with_the_platform_meaning(manifest):
    used = {code for entry in manifest["tools"] for code in entry["refusal_codes"]}
    assert used & tm.RESERVED_CODES <= tm.MODULE_USES_RESERVED, used & tm.RESERVED_CODES
    assert tm.MODULE_USES_RESERVED <= tm.RESERVED_CODES


def test_every_listed_router_contributes_all_of_its_routes():
    """No router is narrowed to a subset: each of its API routes is a listed operation."""
    from fastapi.routing import APIRoute

    registered = tm.registered_routes()
    for name in tm.ROUTER_MODULES:
        try:
            router = importlib.import_module(name).router
        except ImportError:
            continue
        for route in router.routes:
            if not isinstance(route, APIRoute):
                continue
            for method in route.methods:
                assert (method, tm.canonical_path(route.path)) in registered, (name, route.path)
