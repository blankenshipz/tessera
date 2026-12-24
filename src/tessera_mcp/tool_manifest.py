"""Agent-loop tool registration manifest, generated from code.

One entry per research API operation (modules, experiments, attempt ledger, research data
when installed): permission, input and output JSON schema, whether it mutates, whether a
retry is idempotent, documented refusal codes, and the MCP tool that reaches it (if any).
Schemas come from the routes' FastAPI models; MCP tool names, scopes and input schemas come
from the registered FastMCP tools. Nothing here runs a loop or calls the control API.

The document follows the platform's v2 registry interface
(``agent-tool-registry-interface-1126``): ``manifest_version`` 2, ``module`` and
``module_version``, and per entry ``preview_commit``, ``as_of_cursor``, ``cost_class``,
``data_class_out`` and ``subtask_inheritable`` beside the v1 fields. Names match
``^[a-z][a-z0-9_]{2,63}$`` (HTTP-only operations are ``api_<endpoint>``).

Permission levels:

* ``read`` – changes nothing.
* ``propose`` – records a proposal or a computed result; never decides.
* ``decide_delegated`` – an agent decision inside an owner-granted delegation.
* ``owner`` – owner only; not loop-callable (``loop_callable`` is false).
"""

from __future__ import annotations

import asyncio
import importlib
import json
import re
import sys
from types import SimpleNamespace
from typing import Any, Literal

from fastapi import FastAPI
from fastapi.routing import APIRoute

Permission = Literal["read", "propose", "decide_delegated", "owner"]
MANIFEST_VERSION = 2
MODULE = "tessera.research"
# Semver (registry interface §8): minor for added tools/fields, major for removals.
MODULE_VERSION = "0.6.0"

ROUTER_MODULES = (
    "tessera_control.research_module_api",
    "tessera_control.research_experiment_api",
    "tessera_control.attempt_ledger_api",
    "tessera_control.research_data_api",
    "tessera_control.plan_seals_api",
    "tessera_control.research_experiment_validate_api",
    "tessera_control.gate_evidence_read_api",
)
MCP_MODULES = {
    "tessera_mcp.module_tools": ("MODULE_TOOL_SCOPES", "register_module_tools"),
    "tessera_mcp.experiment_tools": ("EXPERIMENT_TOOL_SCOPES", "register_experiment_tools"),
    "tessera_mcp.attempt_tools": ("ATTEMPT_TOOL_SCOPES", "register_attempt_tools"),
    "tessera_mcp.data_tools": ("DATA_TOOL_SCOPES", "register_data_tools"),
    "tessera_mcp.gate_read_tools": ("GATE_READ_TOOL_SCOPES", "register_gate_read_tools"),
}
# Output models for listed reads whose route returns an undeclared dict (module, name).
OUTPUT_MODELS: dict[tuple[str, str], tuple[str, str]] = {
    ("GET", "/gate-evidence/split-locks/{lock_id}"): (
        "tessera_control.gate_evidence_read_models",
        "SplitLockOut",
    ),
    ("GET", "/gate-evidence/experiment-attempts/{attempt_id}/split-binding"): (
        "tessera_control.gate_evidence_read_models",
        "AttemptSplitBindingOut",
    ),
}
# ``/experiment-definitions`` is the plan-and-gate alias of ``/experiments``.
ALIAS_PREFIXES = (("/experiment-definitions", "/experiments"),)

R, P, D, OWN = "read", "propose", "decide_delegated", "owner"
# Every research operation, keyed by (method, canonical path). A route without an entry
# fails the manifest test, so a new route has to declare its permission here.
OPERATIONS: dict[tuple[str, str], Permission] = {
    ("GET", "/modules"): R,
    ("GET", "/modules/proposals"): R,
    ("GET", "/modules/proposals/{proposal_id}"): R,
    ("GET", "/modules/{module_id}"): R,
    ("POST", "/modules/{module_id}/enable"): P,
    ("POST", "/modules/{module_id}/disable"): P,
    ("POST", "/modules/{module_id}/configure"): P,
    ("POST", "/modules/proposals/{proposal_id}/withdraw"): P,
    ("POST", "/modules/proposals/{proposal_id}/delegated-decision"): D,
    ("POST", "/modules/proposals/{proposal_id}/approve"): OWN,
    ("POST", "/modules/proposals/{proposal_id}/reject"): OWN,
    ("GET", "/experiments"): R,
    ("GET", "/experiments/{experiment_id}"): R,
    ("GET", "/experiments/versions/{version_id}"): R,
    ("POST", "/experiments/{experiment_id}/judge"): R,
    ("POST", "/experiments/bindings/check"): R,
    ("GET", "/experiments/versions/{version_id}/lock-preview"): R,
    ("POST", "/experiments/versions/{version_id}/lock-commit"): P,
    ("POST", "/experiments"): P,
    ("POST", "/experiments/{experiment_id}/versions"): P,
    ("POST", "/experiments/versions/{version_id}/withdraw"): P,
    ("POST", "/experiments/versions/{version_id}/delegated-decision"): D,
    ("POST", "/experiments/versions/{version_id}/lock"): OWN,
    ("POST", "/experiments/versions/{version_id}/reject"): OWN,
    ("GET", "/attempt-programs"): R,
    ("GET", "/attempt-programs/{program_id}"): R,
    ("GET", "/attempt-programs/{program_id}/budget"): R,
    ("GET", "/attempt-programs/{program_id}/attempts"): R,
    ("GET", "/attempt-programs/{program_id}/attempts/{entry_id}"): R,
    ("GET", "/attempt-programs/{program_id}/enrollment-proposals"): R,
    ("GET", "/attempt-programs/{program_id}/enrollment-proposals/{proposal_id}"): R,
    ("GET", "/attempt-programs/{program_id}/scores"): R,
    ("GET", "/attempt-programs/{program_id}/scores/{score_id}"): R,
    ("GET", "/attempt-programs/{program_id}/score-computes"): R,
    ("POST", "/attempt-programs/{program_id}/enrollment-proposals"): P,
    ("POST", "/attempt-programs/{program_id}/scores/compute"): R,
    ("POST", "/attempt-programs/{program_id}/scores"): P,
    ("POST", "/attempt-programs"): OWN,
    ("POST", "/attempt-programs/{program_id}/attempts"): OWN,
    ("POST", "/attempt-programs/{program_id}/experiments"): OWN,
    ("POST", "/attempt-programs/{program_id}/enrollment-proposals/{proposal_id}/decide"): OWN,
    ("POST", "/attempt-programs/{program_id}/spend"): OWN,
    ("POST", "/attempt-programs/{program_id}/exclusions"): OWN,
    ("GET", "/operator/attempt-ledger-refusals"): OWN,
    ("POST", "/operator/attempt-ledger-refusals/{campaign_id}/repair"): OWN,
    ("POST", "/operator/attempt-ledger-refusals/{campaign_id}/acknowledge"): OWN,
    ("GET", "/data/connectors"): R,
    ("POST", "/data/connectors/{connector_id}/resync"): OWN,
    ("POST", "/data/connectors/{connector_id}/validate"): OWN,
    ("POST", "/data/connectors/{connector_id}/replay"): OWN,
    ("POST", "/data/requests/clear-stale"): OWN,
    ("GET", "/data/storage"): R,
    ("GET", "/data/requests"): R,
    ("GET", "/data/requests/{request_id}"): R,
    ("GET", "/data/journal/{connector_id}"): R,
    ("GET", "/data/logs/{connector_id}/verify"): R,
    ("GET", "/data/cuts/{request_id}/export"): R,
    ("GET", "/data/cuts/{request_id}/availability"): R,
    ("GET", "/data/snapshots/{snapshot_id}/availability"): R,
    ("POST", "/data/availability-check"): R,
    ("POST", "/data/ingests"): P,
    ("POST", "/data/cuts"): P,
    ("POST", "/data/cuts/adopt"): OWN,
    ("POST", "/data/fold-cuts"): P,
    ("POST", "/data/fold-cuts/plan"): R,
    ("GET", "/data/fold-cuts/{plan_digest}"): R,
    ("GET", "/data/sealed-windows"): R,
    ("POST", "/data/requests/{request_id}/withdraw"): P,
    ("POST", "/data/ingests/{request_id}/run"): OWN,
    ("POST", "/data/cuts/{request_id}/execute"): OWN,
    ("POST", "/data/requests/{request_id}/reject"): OWN,
    ("GET", "/data/licence-policies"): R,
    ("GET", "/data/licence-policies/{policy_id}"): R,
    ("POST", "/data/licence-policies"): P,
    ("POST", "/data/licence-policies/{policy_id}/withdraw"): P,
    ("POST", "/data/licence-policies/{policy_id}/approve"): OWN,
    ("POST", "/data/licence-policies/{policy_id}/reject"): OWN,
    ("POST", "/data/licence-policies/{policy_id}/revoke"): OWN,
    ("GET", "/projects/{project_id}/plan-seals"): R,
    ("GET", "/gate-evidence/split-locks/{lock_id}"): R,
    ("GET", "/gate-evidence/experiment-attempts/{attempt_id}/split-binding"): R,
    ("POST", "/experiments/validate"): R,
    ("GET", "/experiment-schema"): R,
}
# The MCP tool that reaches each operation. Owner operations have none by design.
TOOL_ROUTES: dict[str, tuple[str, str]] = {
    "tessera_modules_list": ("GET", "/modules"),
    "tessera_module_status": ("GET", "/modules/{module_id}"),
    "tessera_module_propose_enable": ("POST", "/modules/{module_id}/enable"),
    "tessera_module_propose_configure": ("POST", "/modules/{module_id}/configure"),
    "tessera_module_propose_disable": ("POST", "/modules/{module_id}/disable"),
    "tessera_module_proposals_list": ("GET", "/modules/proposals"),
    "tessera_module_proposal_get": ("GET", "/modules/proposals/{proposal_id}"),
    "tessera_module_proposal_withdraw": ("POST", "/modules/proposals/{proposal_id}/withdraw"),
    "tessera_module_delegated_decision": (
        "POST",
        "/modules/proposals/{proposal_id}/delegated-decision",
    ),
    "tessera_experiments_list": ("GET", "/experiments"),
    "tessera_experiment_status": ("GET", "/experiments/{experiment_id}"),
    "tessera_experiment_propose": ("POST", "/experiments"),
    "tessera_experiment_propose_version": ("POST", "/experiments/{experiment_id}/versions"),
    "tessera_experiment_version_get": ("GET", "/experiments/versions/{version_id}"),
    "tessera_experiment_judge": ("POST", "/experiments/{experiment_id}/judge"),
    "tessera_experiment_binding_check": ("POST", "/experiments/bindings/check"),
    "tessera_experiment_version_withdraw": (
        "POST",
        "/experiments/versions/{version_id}/withdraw",
    ),
    "tessera_experiment_delegated_decision": (
        "POST",
        "/experiments/versions/{version_id}/delegated-decision",
    ),
    "tessera_experiment_lock_preview": ("GET", "/experiments/versions/{version_id}/lock-preview"),
    "tessera_experiment_lock_commit": ("POST", "/experiments/versions/{version_id}/lock-commit"),
    "tessera_attempt_programs_list": ("GET", "/attempt-programs"),
    "tessera_attempt_program_status": ("GET", "/attempt-programs/{program_id}"),
    "tessera_attempt_budget": ("GET", "/attempt-programs/{program_id}/budget"),
    "tessera_attempts_list": ("GET", "/attempt-programs/{program_id}/attempts"),
    "tessera_attempt_status": ("GET", "/attempt-programs/{program_id}/attempts/{entry_id}"),
    "tessera_attempt_scores_list": ("GET", "/attempt-programs/{program_id}/scores"),
    "tessera_attempt_score_status": ("GET", "/attempt-programs/{program_id}/scores/{score_id}"),
    "tessera_attempt_score_computes_list": (
        "GET",
        "/attempt-programs/{program_id}/score-computes",
    ),
    "tessera_attempt_enrollment_proposals_list": (
        "GET",
        "/attempt-programs/{program_id}/enrollment-proposals",
    ),
    "tessera_attempt_enrollment_proposal_get": (
        "GET",
        "/attempt-programs/{program_id}/enrollment-proposals/{proposal_id}",
    ),
    "tessera_attempt_score_compute": ("POST", "/attempt-programs/{program_id}/scores/compute"),
    "tessera_attempt_enroll_propose": (
        "POST",
        "/attempt-programs/{program_id}/enrollment-proposals",
    ),
    "tessera_attempt_score_propose": ("POST", "/attempt-programs/{program_id}/scores"),
    "tessera_data_connectors": ("GET", "/data/connectors"),
    "tessera_data_storage": ("GET", "/data/storage"),
    "tessera_data_licence_policies": ("GET", "/data/licence-policies"),
    "tessera_data_licence_policy": ("GET", "/data/licence-policies/{policy_id}"),
    "tessera_data_propose_licence_policy": ("POST", "/data/licence-policies"),
    "tessera_data_withdraw_licence_policy": (
        "POST",
        "/data/licence-policies/{policy_id}/withdraw",
    ),
    "tessera_data_requests": ("GET", "/data/requests"),
    "tessera_data_request": ("GET", "/data/requests/{request_id}"),
    "tessera_data_journal": ("GET", "/data/journal/{connector_id}"),
    "tessera_data_verify_log": ("GET", "/data/logs/{connector_id}/verify"),
    "tessera_data_cut_export": ("GET", "/data/cuts/{request_id}/export"),
    "tessera_data_cut_availability": ("GET", "/data/cuts/{request_id}/availability"),
    "tessera_data_snapshot_availability": ("GET", "/data/snapshots/{snapshot_id}/availability"),
    "tessera_data_availability_check": ("POST", "/data/availability-check"),
    "tessera_data_propose_ingest": ("POST", "/data/ingests"),
    "tessera_data_propose_cut": ("POST", "/data/cuts"),
    "tessera_data_propose_fold_cuts": ("POST", "/data/fold-cuts"),
    "tessera_data_plan_fold_cuts": ("POST", "/data/fold-cuts/plan"),
    "tessera_data_fold_cuts": ("GET", "/data/fold-cuts/{plan_digest}"),
    "tessera_data_sealed_windows": ("GET", "/data/sealed-windows"),
    "tessera_data_withdraw": ("POST", "/data/requests/{request_id}/withdraw"),
    "tessera_plan_seals": ("GET", "/projects/{project_id}/plan-seals"),
    "tessera_split_lock": ("GET", "/gate-evidence/split-locks/{lock_id}"),
    "tessera_attempt_split_binding": (
        "GET",
        "/gate-evidence/experiment-attempts/{attempt_id}/split-binding",
    ),
    "tessera_experiment_validate": ("POST", "/experiments/validate"),
    "tessera_experiment_schema": ("GET", "/experiment-schema"),
}
# Side effects a caller cannot see from the operation's own record (see the catalog).
SIDE_EFFECTS: dict[tuple[str, str], str] = {
    ("POST", "/experiments/versions/{version_id}/lock"): (
        "writes attempt-ledger lock entries for every program the experiment is enrolled in; "
        "may stop running campaigns (accept_impact); lock-preview lists both"
    ),
    ("POST", "/experiments/versions/{version_id}/lock-commit"): (
        "writes the attempt-ledger lock entries and stops the campaigns its lock-preview "
        "listed, only while preview_digest holds (preview_stale otherwise)"
    ),
    ("POST", "/modules/proposals/{proposal_id}/approve"): (
        "may stop running campaigns (gated by accept_impact)"
    ),
    ("POST", "/attempt-programs/{program_id}/scores"): (
        "recomputes the score and records it; with expected_result_digest from scores/compute "
        "a different result is refused (score_result_changed)"
    ),
    ("POST", "/attempt-programs/{program_id}/scores/compute"): (
        "a gate compute appends one compute record; a retry is a second look"
    ),
    ("POST", "/data/ingests/{request_id}/run"): "fetches from the connector's network source",
    ("POST", "/data/connectors/{connector_id}/validate"): (
        "fetches from the connector's network source and keeps the raw download; no row is written"
    ),
}
# The commit side of a preview/commit pair: it requires the preview's digest.
PREVIEW_COMMIT: frozenset[tuple[str, str]] = frozenset(
    {("POST", "/experiments/versions/{version_id}/lock-commit")}
)
# Default ``free``; an ingest run or validation pays the connector's declared cost per run.
COST_CLASS: dict[tuple[str, str], str] = {
    ("POST", "/data/ingests/{request_id}/run"): "metered_provider",
    ("POST", "/data/connectors/{connector_id}/validate"): "metered_provider",
}
# Default ``private_derived`` (fail-closed); a cut export returns the dated rows themselves.
DATA_CLASS_OUT: dict[tuple[str, str], str] = {
    ("GET", "/data/cuts/{request_id}/export"): "private",
}
# Platform-reserved refusal codes (registry interface §7). A module code may carry one of
# these names only with the platform's meaning; ``MODULE_USES_RESERVED`` lists those uses.
RESERVED_CODES = frozenset(
    {
        "forbidden",
        "invalid",
        "invalid_request",
        "owner_only",
        "tool_not_allowed",
        "catalog_digest_mismatch",
        "budget_exceeded",
        "outside_delegation",
        "self_approval",
        "preview_required",
        "preview_mismatch",
        "preview_stale",
        "preview_expired",
        "cursor_unknown",
        "run_stopped",
        "killed",
        "data_class_refused",
    }
)
MODULE_USES_RESERVED = frozenset(
    {
        "forbidden",
        "invalid",
        "invalid_request",
        "outside_delegation",  # outside an owner delegation; escalated to the owner
        "preview_stale",  # lock-commit: the state moved since the preview; the effect may differ
    }
)
_GENERIC = ("forbidden", "invalid", "invalid_request")
_CODE = re.compile(r"`([a-z][a-z0-9_]{2,63})`")


def canonical_path(path: str) -> str:
    for alias, canonical in ALIAS_PREFIXES:
        if path == alias or path.startswith(alias + "/"):
            return canonical + path[len(alias) :]
    return path


def _routers() -> list[Any]:
    routers = []
    for name in ROUTER_MODULES:
        try:
            router = importlib.import_module(name).router
        except ImportError:
            continue
        routers.append(router)
    return routers


def _declare_output_models(spec: dict[str, Any]) -> None:
    """Describe the ``OUTPUT_MODELS`` reads' 200 responses with their models."""
    schemas = spec.setdefault("components", {}).setdefault("schemas", {})
    for (method, path), (module, name) in OUTPUT_MODELS.items():
        operation = spec["paths"].get(path, {}).get(method.lower())
        if operation is None:
            continue
        model = getattr(importlib.import_module(module), name)
        schema = model.model_json_schema(ref_template="#/components/schemas/{model}")
        schemas.update(schema.pop("$defs", {}))
        schemas[name] = schema
        content = operation["responses"]["200"].setdefault("content", {})
        content["application/json"] = {"schema": {"$ref": f"#/components/schemas/{name}"}}


def _uses_idempotency_key(route: APIRoute) -> bool:
    pending = list(route.dependant.dependencies)
    while pending:
        dependant = pending.pop()
        if getattr(dependant.call, "__name__", "") == "idempotency_key":
            return True
        pending.extend(dependant.dependencies)
    return False


def _schema(value: dict[str, Any] | None) -> dict[str, Any] | None:
    if value is None:
        return None
    return json.loads(json.dumps(value).replace("#/components/schemas/", "#/$defs/"))


def _input_schema(operation: dict[str, Any]) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    required: list[str] = []
    for parameter in operation.get("parameters", []):
        if parameter["in"] not in ("path", "query"):
            continue
        properties[parameter["name"]] = parameter.get("schema", {})
        if parameter.get("required"):
            required.append(parameter["name"])
    body = operation.get("requestBody")
    if body is not None:
        properties["body"] = body["content"]["application/json"]["schema"]
        if body.get("required"):
            required.append("body")
    return _schema({"type": "object", "properties": properties, "required": required})


def _output_schema(operation: dict[str, Any]) -> dict[str, Any] | None:
    for status, response in sorted(operation["responses"].items()):
        if status.startswith("2"):
            schema = response.get("content", {}).get("application/json", {}).get("schema")
            return _schema(schema)
    return None


def _as_of_cursor(operation: dict[str, Any]) -> str:
    """``accepts_and_echoes`` for a pinned read (``research_read_cursor``: the body carries
    ``cursor``, or the ``X-Tessera-Cursor`` header for byte-compatible run reads)."""
    names = {p.get("name") for p in operation.get("parameters", [])}
    return "accepts_and_echoes" if "as_of_cursor" in names else "none"


def _refusal_codes(
    operation: dict[str, Any],
    has_path_params: bool,
    components: dict[str, Any] | None = None,
) -> list[str]:
    """Codes named in backticks in the 4xx descriptions, less the response models' own field
    names (``reasons``); a ``DelegationRefusedOut`` response always carries
    ``outside_delegation``."""
    schemas = (components or {}).get("schemas", {})
    codes = set(_GENERIC)
    if has_path_params:
        codes.add("not_found")
    for status, response in operation["responses"].items():
        if not status.startswith("4"):
            continue
        schema = response.get("content", {}).get("application/json", {}).get("schema", {})
        models = {
            ref.rsplit("/", 1)[-1]
            for ref in [schema.get("$ref", "")]
            + [item.get("$ref", "") for item in schema.get("anyOf", [])]
            if ref
        }
        fields = {name for model in models for name in schemas.get(model, {}).get("properties", {})}
        codes.update(set(_CODE.findall(response.get("description", ""))) - fields)
        if "DelegationRefusedOut" in models:
            codes.add("outside_delegation")
    return sorted(codes)


async def _mcp_tools() -> dict[str, dict[str, Any]]:
    from mcp.server.fastmcp import FastMCP

    from tessera_mcp.client import ControlClient

    # Registration only: the stub config is never used to make a request.
    client = ControlClient(SimpleNamespace(project_id=None, default_project_id=None))
    tools: dict[str, dict[str, Any]] = {}
    for name, (scopes_name, register_name) in MCP_MODULES.items():
        try:
            module = importlib.import_module(name)
        except ImportError:
            continue
        scopes = getattr(module, scopes_name)
        server = FastMCP("tool-manifest")
        getattr(module, register_name)(server, client)
        for tool in await server.list_tools():
            annotations = tool.annotations
            tools[tool.name] = {
                "scope": scopes[tool.name],
                "input_schema": tool.inputSchema,
                "read_only_hint": None if annotations is None else annotations.readOnlyHint,
                "idempotent_hint": None if annotations is None else annotations.idempotentHint,
            }
    return tools


def registered_mcp_tools() -> dict[str, dict[str, Any]]:
    """The research MCP tools as FastMCP registers them, with their scope."""
    return asyncio.run(_mcp_tools())


def registered_routes() -> dict[tuple[str, str], list[str]]:
    """Every research route as (method, canonical path) → the concrete paths serving it."""
    found: dict[tuple[str, str], list[str]] = {}
    for router in _routers():
        for route in router.routes:
            if not isinstance(route, APIRoute):
                continue
            for method in sorted(route.methods):
                key = (method, canonical_path(route.path))
                found.setdefault(key, []).append(route.path)
    return found


def build_manifest() -> dict[str, Any]:
    """The manifest as a JSON-ready dict, ordered so it is byte-stable for one code tree."""
    app = FastAPI(title="tessera research tools")
    for router in _routers():
        app.include_router(router)
    spec = app.openapi()
    _declare_output_models(spec)
    routes = {
        (method, route.path): route
        for router in _routers()
        for route in router.routes
        if isinstance(route, APIRoute)
        for method in route.methods
    }
    mcp = registered_mcp_tools()
    by_operation = {operation: name for name, operation in TOOL_ROUTES.items() if name in mcp}
    entries = []
    for (method, path), paths in sorted(registered_routes().items()):
        permission = OPERATIONS[(method, path)]
        concrete = path if path in paths else paths[0]
        operation = spec["paths"][concrete][method.lower()]
        route = routes[(method, concrete)]
        tool = by_operation.get((method, path))
        has_key = _uses_idempotency_key(route)
        read_post = method == "POST" and permission == "read"
        entries.append(
            {
                "name": tool or f"api_{route.endpoint.__name__}",
                "method": method,
                "path": path,
                "aliases": sorted(p for p in paths if p != path),
                "permission": permission,
                "loop_callable": permission != "owner",
                "mcp_tool": tool,
                "mcp_scope": None if tool is None else mcp[tool]["scope"],
                "mcp_input_schema": None if tool is None else mcp[tool]["input_schema"],
                "input_schema": _input_schema(operation),
                "output_schema": _output_schema(operation),
                "mutates": method != "GET" and not read_post,
                "idempotent": method == "GET" or read_post or has_key,
                "idempotency_key_required": has_key,
                "refusal_codes": _refusal_codes(operation, "{" in path, spec.get("components")),
                "side_effects": SIDE_EFFECTS.get((method, path)),
                "preview_commit": (method, path) in PREVIEW_COMMIT,
                "as_of_cursor": _as_of_cursor(operation),
                "cost_class": COST_CLASS.get((method, path), "free"),
                "data_class_out": DATA_CLASS_OUT.get((method, path), "private_derived"),
                "subtask_inheritable": permission in ("read", "propose"),
            }
        )
    defs = _schema(spec.get("components", {}).get("schemas", {}))
    return {
        "manifest_version": MANIFEST_VERSION,
        "module": MODULE,
        "module_version": MODULE_VERSION,
        "refusal_shape": {"detail": "string", "code": "string"},
        "permissions": {
            "read": "changes nothing",
            "propose": "records a proposal or computed result; never decides",
            "decide_delegated": "agent decision inside an owner-granted delegation",
            "owner": "owner only; not loop-callable",
        },
        "tools": entries,
        "$defs": dict(sorted(defs.items())),
    }


def main() -> int:
    json.dump(build_manifest(), sys.stdout, indent=2, sort_keys=False)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
