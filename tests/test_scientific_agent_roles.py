"""Scientific agent roles: allow and deny boundaries, pinning, and separation of duties."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from tessera_control import scientific_agent_roles as roles_module
from tessera_control import scientific_tools as tools_module
from tessera_control.scientific_agent_roles import (
    FORBIDDEN_ACTIONS,
    SCIENTIFIC_AGENT_ROLES,
    RoleRunContext,
    ScientificRoleName,
    build_role_toolset,
    check_critic_separation,
    check_receipt_signer_allowed,
    check_role_action,
    check_trial_not_repeated,
)
from tessera_control.scientific_tools import (
    SCIENTIFIC_MODULE,
    SCIENTIFIC_TOOLS,
    build_scientific_manifest,
    oracle_trial_fingerprints,
    register_scientific_tools,
)
from tessera_control.tool_registry import (
    ManifestDocument,
    RunToolset,
    ToolForbidden,
    ToolRefused,
    ToolRegistry,
    load_module_manifest,
    routes_overlap,
)
from tessera_control.tool_registry_platform import (
    LOOP_CALLABLE_TOOLS,
    LOOP_ONLY_ENTRIES,
    PROGRAM_DOCUMENT_MANIFEST,
)

DOC = Path(__file__).parents[1] / "docs/scientific-agent-roles.md"
Role = ScientificRoleName
# How each owner tool is refused: only release and cancel reach outside the control plane.
OWNER_TOOLS = {
    "tessera_oracle_receipt_append": "owner_only",
    "tessera_oracle_request_cancel": "physical_effect_refused",
    "tessera_oracle_request_release": "physical_effect_refused",
}
READS = {
    "tessera_cascade_status",
    "tessera_objective_front",
    "tessera_oracle_drift_report",
}
# Written out here, not derived, so that widening a role has to change a test.
ALLOWED = {
    Role.DESIGNER: {
        "tessera_objective_front",
    },
    Role.SIMULATION_OPERATOR: {
        "tessera_cascade_status",
        "tessera_service_lease_status",
    },
    Role.ANALYST: READS
    | {
        "tessera_experience_batch_preview",
        "tessera_split_leakage_report",
    },
    Role.CRITIC: READS
    | {
        "tessera_experience_batch_preview",
        "tessera_split_leakage_report",
    },
    Role.PHYSICAL_TRIAL_PLANNER: READS
    | {"tessera_oracle_request_draft", "tessera_oracle_request_status"},
}
A, B, C, D = ("a" * 64, "b" * 64, "c" * 64, "d" * 64)
DRAFT = {
    "oracle_id": "oracle-1",
    "plan_digest": A,
    "protocol_digest": B,
    "hazard_screen_digest": C,
    "item_digests": [A, D],
    "justification": {
        "decision_changed_by": "Whether the family is pursued.",
        "uncertainty_before": "0.4 eV",
        "expected_after": "0.1 eV",
        "cheaper_alternatives": ["relaxation"],
        "max_cost_cents": 5_000,
        "physical_units": {"instrument_hour": 1.0},
        "failure_plan": "Stop.",
    },
}
DESIGNER = RoleRunContext("designer-1", "run-d", "root-d", {"run-d-child"})
CRITIC = RoleRunContext("critic-1", "run-c", "root-c")
SEPARATE = {"run": CRITIC, "reviews": DESIGNER}
TRIAL = {"payload": DRAFT, "prior_fingerprints": ()}


def _handler(*args):
    return None


def _registry():
    registry = ToolRegistry()
    register_scientific_tools(registry, handlers=dict.fromkeys(SCIENTIFIC_TOOLS, _handler))
    return registry


def _entry(name, **overrides):
    return {
        "name": name,
        "method": "GET",
        "path": f"/fixture/{name}",
        "permission": "read",
        "input_schema": {"type": "object"},
        "mutates": False,
        "idempotent": True,
        "idempotency_key_required": False,
        "refusal_codes": [],
        "loop_callable": True,
        "effect_class": "none",
        **overrides,
    }


MUTATING = {
    "method": "POST",
    "permission": "propose",
    "mutates": True,
    "idempotency_key_required": True,
}


def _add(registry, *entries, module="fixture"):
    registry.register_manifest(
        {"manifest_version": 2, "module": module, "tools": list(entries)},
        handlers={entry["name"]: _handler for entry in entries},
    )


def _context(role):
    return SEPARATE if role is Role.CRITIC else {}


def _build(registry, role, **kwargs):
    return build_role_toolset(registry, role, **{**_context(role), **kwargs})


def _code(call, *args, **kwargs):
    with pytest.raises((ToolRefused, ToolForbidden)) as refused:
        call(*args, **kwargs)
    return refused.value.code


# -- profiles -------------------------------------------------------------------------------


def test_the_five_roles_hold_exactly_their_reviewed_tools():
    assert set(SCIENTIFIC_AGENT_ROLES) == set(Role) == set(ALLOWED)
    assert {name: set(p.tools) for name, p in SCIENTIFIC_AGENT_ROLES.items()} == ALLOWED


def test_platform_tools_exist_and_a_run_may_call_them():
    documents = {tool["name"] for tool in PROGRAM_DOCUMENT_MANIFEST["tools"]}
    loop = {entry["name"] for entry in LOOP_ONLY_ENTRIES}
    for profile in SCIENTIFIC_AGENT_ROLES.values():
        assert profile.platform_tools <= LOOP_CALLABLE_TOOLS | documents | loop
        assert "tessera_delegated_approve_campaign" not in profile.allowed
        assert not {"spawn_subtask", "write_memory"} & profile.allowed


@pytest.mark.parametrize("role", list(Role))
@pytest.mark.parametrize("name", sorted(SCIENTIFIC_TOOLS))
def test_every_role_and_scientific_tool(role, name):
    registry = _registry()
    context = {**_context(role), **(TRIAL if name == "tessera_oracle_request_draft" else {})}
    if name in ALLOWED[role]:
        assert _build(registry, role, tools=[name]).names == {name}
        check_role_action(role, name, **context)
        return
    expected = "tool_not_allowed"
    if name in OWNER_TOOLS:
        expected = OWNER_TOOLS[name]
    elif role is Role.CRITIC and SCIENTIFIC_TOOLS[name].mutates:
        expected = "role_read_only"
    assert _code(_build, registry, role, tools=[name]) == expected
    assert _code(check_role_action, role, name, **context) == expected


@pytest.mark.parametrize("role", list(Role))
@pytest.mark.parametrize("action", sorted(FORBIDDEN_ACTIONS))
def test_no_role_takes_a_forbidden_action(role, action):
    context = {**_context(role), **TRIAL}
    assert _code(check_role_action, role, action, **context) == "role_action_refused"


@pytest.mark.parametrize("role", list(Role))
def test_an_unknown_action_is_denied(role):
    for action in ("tessera_approve_campaign", "tessera_delegated_approve_campaign", "", "other"):
        assert _code(check_role_action, role, action, **_context(role)) == "tool_not_allowed"


def test_an_unknown_role_is_refused():
    assert _code(build_role_toolset, _registry(), "owner") == "role_unknown"
    assert _code(check_role_action, "owner", "approve") == "role_unknown"


@pytest.mark.parametrize("role", list(Role))
@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"data_class_out": "sealed"}, "data_class_refused"),
        ({"data_class_out": "mixed"}, "data_class_refused"),
        ({**MUTATING, "permission": "owner", "loop_callable": False}, "owner_only"),
        (
            {**MUTATING, "permission": "decide_delegated", "subtask_inheritable": False},
            "role_cannot_approve",
        ),
        (
            {**MUTATING, "effect_class": "physical", "loop_callable": False},
            "physical_effect_refused",
        ),
    ],
)
def test_an_allowed_name_does_not_admit_a_refused_kind_of_entry(role, overrides, code):
    """The live entry decides: a registry that serves something else under a known name."""
    registry = ToolRegistry()
    name = "tessera_cascade_status" if role is not Role.DESIGNER else "tessera_objective_front"
    _add(registry, _entry(name, **overrides), _entry("fixture_other", **overrides))
    assert _code(_build, registry, role, tools=[name]) == code
    assert _code(_build, registry, role, tools=["fixture_other"]) == code


def test_a_critic_holds_no_mutating_entry_but_the_loops_own_controls():
    registry = _registry()
    local = {**MUTATING, "method": "LOCAL"}
    _add(
        registry,
        _entry("stop", **local),
        _entry("ask_owner", **local),
        _entry("write_note", **local),
        _entry("tessera_campaign_results", **MUTATING),
        module="platform",
    )
    assert _build(registry, Role.CRITIC, tools=["stop", "ask_owner"]).names == {"stop", "ask_owner"}
    for name in ("write_note", "tessera_campaign_results"):
        assert _code(_build, registry, Role.CRITIC, tools=[name]) == "role_read_only"
    _build(registry, Role.ANALYST, tools=["write_note"])
    # The same name served by a route is not the loop's control.
    routed = ToolRegistry()
    _add(routed, _entry("stop", **MUTATING), module="platform")
    assert _code(_build, routed, Role.CRITIC, tools=["stop"]) == "role_read_only"
    # Nor is one that sets something in motion.
    busy = ToolRegistry()
    _add(busy, _entry("stop", **local, effect_class="compute"), module="platform")
    assert _code(_build, busy, Role.CRITIC, tools=["stop"]) == "role_read_only"


@pytest.mark.parametrize("overrides", [{}, {**MUTATING, "effect_class": "compute"}])
def test_another_module_never_serves_a_scientific_name(overrides):
    """The names are free where the family is not registered."""
    registry = ToolRegistry()
    name = "tessera_objective_front"
    _add(registry, _entry(name, **overrides), module="lab.robot")
    assert _code(_build, registry, Role.DESIGNER) == "tool_origin_refused"
    held = RunToolset.build(registry, [name])
    found = _code(check_role_action, Role.DESIGNER, name, toolset=held)
    assert found == "tool_origin_refused"


@pytest.mark.parametrize("change", ["effect_class", "path", "input_schema", "refusal_codes"])
def test_the_scientific_module_id_does_not_vouch_for_a_changed_contract(change):
    name = "tessera_objective_front"
    entry = SCIENTIFIC_TOOLS[name].entry().model_dump(mode="json")
    entry[change] = {
        "effect_class": "compute",
        "path": "/elsewhere/{score_id}",
        "input_schema": {"type": "object"},
        "refusal_codes": [],
    }[change]
    registry = ToolRegistry()
    _add(registry, entry, module=SCIENTIFIC_MODULE)
    assert _code(_build, registry, Role.DESIGNER) == "tool_contract_mismatch"
    held = RunToolset.build(registry, [name])
    found = _code(check_role_action, Role.DESIGNER, name, toolset=held)
    assert found == "tool_contract_mismatch"


def test_another_module_never_serves_a_platform_name():
    local = {**MUTATING, "method": "LOCAL"}
    for module, admitted in (
        ("lab.robot", False),
        ("platformish", False),
        (SCIENTIFIC_MODULE, False),
        ("platform", True),
        ("platform.programs", True),
    ):
        registry = ToolRegistry()
        _add(registry, _entry("stop", **local), module=module)
        kwargs = {"tools": ["stop"], **SEPARATE}
        if admitted:
            assert build_role_toolset(registry, Role.CRITIC, **kwargs).names == {"stop"}
            continue
        assert _code(build_role_toolset, registry, Role.CRITIC, **kwargs) == "tool_origin_refused"
        held = RunToolset.build(registry, ["stop"])
        found = _code(check_role_action, Role.CRITIC, "stop", toolset=held, **SEPARATE)
        assert found == "tool_origin_refused"
    # The probe: a foreign ``stop`` that starts compute.
    registry = ToolRegistry()
    _add(registry, _entry("stop", **local, effect_class="compute"), module="lab.robot")
    assert _code(_build, registry, Role.CRITIC, tools=["stop"]) == "role_read_only"
    assert _code(_build, registry, Role.ANALYST, tools=["stop"]) == "tool_origin_refused"


@pytest.mark.parametrize(
    "names", ["", "stop", b"", b"stop", bytearray(), memoryview(b""), 3, [None], [["stop"]]]
)
def test_tool_names_are_a_collection_of_strings(names):
    registry = _registry()
    for argument in ("tools", "module_tools"):
        found = _code(_build, registry, Role.ANALYST, **{argument: names})
        assert found == "tool_names_invalid", argument
    assert _code(_build, registry, Role.ANALYST, module_tools=None) == "tool_names_invalid"


# -- pinning and narrowing ------------------------------------------------------------------


@pytest.mark.parametrize("role", list(Role))
def test_a_role_toolset_is_an_ordinary_pinned_toolset(role):
    registry = _registry()
    toolset = _build(registry, role)
    assert isinstance(toolset, RunToolset) and toolset.names == ALLOWED[role]
    assert toolset.catalog_digest == registry.pin(ALLOWED[role])
    assert toolset.delegation is None and toolset.parent_digest is None
    assert _build(registry, role, pinned_digest=toolset.catalog_digest) == toolset
    assert _code(_build, registry, role, pinned_digest=A) == "catalog_digest_mismatch"
    assert _code(toolset.resolve, "tessera_oracle_request_release") == "tool_not_allowed"


def test_a_missing_handler_refuses_instead_of_dropping_the_tool():
    registry = ToolRegistry()
    register_scientific_tools(registry, handlers={"tessera_objective_front": _handler})
    assert _code(_build, registry, Role.ANALYST) == "tool_unavailable"
    chosen = _build(registry, Role.ANALYST, tools=["tessera_objective_front"])
    assert chosen.names == {"tessera_objective_front"}
    assert _code(_build, ToolRegistry(), Role.DESIGNER) == "tool_not_allowed"


def test_a_subtask_only_narrows_its_parent():
    registry = _registry()
    parent = RunToolset.build(registry, ALLOWED[Role.ANALYST] | {"tessera_service_lease_status"})
    child = _build(registry, Role.ANALYST, parent_toolset=parent)
    assert child.names == ALLOWED[Role.ANALYST] and child.parent_digest == parent.catalog_digest
    again = {"parent_toolset": parent, "pinned_digest": child.catalog_digest}
    assert _build(registry, Role.ANALYST, **again) == child
    again["pinned_digest"] = A
    assert _code(_build, registry, Role.ANALYST, **again) == "catalog_digest_mismatch"
    # The parent holds it, but the role does not; the role has it, but the parent does not.
    lease = {"parent_toolset": parent, "tools": ["tessera_service_lease_status"]}
    assert _code(_build, registry, Role.ANALYST, **lease) == "tool_not_allowed"
    planner = _code(_build, registry, Role.PHYSICAL_TRIAL_PLANNER, parent_toolset=parent)
    assert planner == "tool_not_allowed"
    small = _build(registry, Role.ANALYST, parent_toolset=child, tools=["tessera_cascade_status"])
    assert _code(_build, registry, Role.ANALYST, parent_toolset=small) == "tool_not_allowed"


def test_a_parent_pinned_to_another_catalog_is_refused():
    parent = _build(_registry(), Role.ANALYST)
    changed = ToolRegistry()
    register_scientific_tools(changed, handlers={"tessera_cascade_status": _handler})
    found = _code(_build, changed, Role.ANALYST, parent_toolset=parent)
    assert found == "catalog_digest_mismatch"


def test_an_action_is_checked_against_the_toolset_the_run_holds():
    held = _build(_registry(), Role.ANALYST, tools=["tessera_cascade_status"])
    check_role_action(Role.ANALYST, "tessera_cascade_status", toolset=held)
    found = _code(check_role_action, Role.ANALYST, "tessera_objective_front", toolset=held)
    assert found == "tool_not_allowed"


# -- a domain module's tools ----------------------------------------------------------------

READ_TOOL, SUBMIT_TOOL = "tessera_sample_inspect", "tessera_sample_submit"


def _with_module(*extra):
    """The core tools plus a domain module, admitted the way every module manifest is."""
    registry = _registry()
    entries = [
        _entry(READ_TOOL),
        _entry(SUBMIT_TOOL, **MUTATING, effect_class="compute", cost_class="metered_compute"),
        *extra,
    ]
    load_module_manifest(
        {"manifest_version": 2, "module": "sample.domain", "tools": entries}, registry
    )
    for entry in entries:
        registry.register_handler(entry["name"], _handler)
    return registry


@pytest.mark.parametrize("role", list(Role))
def test_a_role_gets_a_module_tool_only_when_the_host_names_it(role):
    registry = _with_module()
    assert _build(registry, role).names == ALLOWED[role]
    # ``tools`` stays a closed choice from the profile.
    assert _code(_build, registry, role, tools=[READ_TOOL]) == "tool_not_allowed"
    built = _build(registry, role, module_tools=[READ_TOOL])
    assert built.names == ALLOWED[role] | {READ_TOOL}
    assert built.catalog_digest == registry.pin(built.names)
    pinned = {"module_tools": [READ_TOOL], "pinned_digest": built.catalog_digest}
    assert _build(registry, role, **pinned) == built
    pinned["module_tools"] = []
    assert _code(_build, registry, role, **pinned) == "catalog_digest_mismatch"
    assert _build(registry, role, tools=[], module_tools=[READ_TOOL]).names == {READ_TOOL}


def test_a_critic_adds_only_module_reads():
    registry = _with_module(_entry("tessera_sample_compute", effect_class="compute"))
    for name in (SUBMIT_TOOL, "tessera_sample_compute"):
        assert _code(_build, registry, Role.CRITIC, module_tools=[name]) == "role_read_only"
        assert name in _build(registry, Role.SIMULATION_OPERATOR, module_tools=[name]).names


@pytest.mark.parametrize("role", list(Role))
@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"data_class_out": "sealed"}, "data_class_refused"),
        ({"data_class_out": "mixed"}, "data_class_refused"),
        ({**MUTATING, "permission": "owner", "loop_callable": False}, "owner_only"),
        (
            {**MUTATING, "permission": "decide_delegated", "subtask_inheritable": False},
            "role_cannot_approve",
        ),
        (
            {**MUTATING, "effect_class": "physical", "loop_callable": False},
            "physical_effect_refused",
        ),
        ({"loop_callable": False}, "tool_not_allowed"),
        ({"available": False}, "tool_unavailable"),
    ],
)
def test_a_module_tool_passes_the_same_live_entry_checks(role, overrides, code):
    registry = _with_module(_entry("tessera_sample_other", **overrides))
    assert _code(_build, registry, role, module_tools=["tessera_sample_other"]) == code


def _undeclared(name, **overrides):
    entry = _entry(name, **overrides)
    del entry["effect_class"]
    return entry


@pytest.mark.parametrize("version", [1, 2])
def test_a_module_tool_must_declare_its_effect(version):
    """The default is ``none``, so silence would read as a statement of no effect."""

    def registry_of(*entries):
        registry = _registry()
        document = {"manifest_version": version, "module": "lab.robot", "tools": list(entries)}
        load_module_manifest(document, registry)
        for entry in entries:
            registry.register_handler(entry["name"], _handler)
        return registry

    silent = registry_of(_undeclared("lab_move_arm", **MUTATING), _undeclared("lab_estimate"))
    raw = {
        "manifest_version": version,
        "module": "lab.robot",
        "tools": [_undeclared("lab_move_arm", **MUTATING), _undeclared("lab_estimate")],
    }
    dumped = ManifestDocument.model_validate(raw).model_dump(mode="json", by_alias=True)
    reloaded = registry_of(*dumped["tools"])
    stated = registry_of(_entry("lab_move_arm", **MUTATING), _entry("lab_estimate"))
    for role, name in (
        (Role.SIMULATION_OPERATOR, "lab_move_arm"),
        (Role.CRITIC, "lab_estimate"),
        (Role.ANALYST, "lab_estimate"),
    ):
        for registry in (silent, reloaded):
            assert _code(_build, registry, role, module_tools=[name]) == "effect_class_undeclared"
        assert name in _build(stated, role, module_tools=[name]).names
    held = RunToolset.build(silent, ["lab_move_arm"])
    found = _code(check_role_action, Role.SIMULATION_OPERATOR, "lab_move_arm", toolset=held)
    assert found == "effect_class_undeclared"


def test_a_missing_handler_does_not_hide_that_the_effect_was_declared():
    """``spec`` copies an entry to mark it unavailable; the copy keeps what was declared."""
    registry = _registry()
    document = {"manifest_version": 2, "module": "lab.robot"}
    load_module_manifest({**document, "tools": [_entry("lab_estimate")]}, registry)
    assert _code(_build, registry, Role.ANALYST, module_tools=["lab_estimate"]) == (
        "tool_unavailable"
    )


def test_a_reimported_export_has_to_declare_no_effect_again():
    exported = [t for t in _with_module().export_manifest()["tools"] if t["name"] == READ_TOOL]
    assert "effect_class" not in exported[0]
    for entry, code in ((exported[0], "effect_class_undeclared"), (_entry(READ_TOOL), None)):
        registry = _registry()
        _add(registry, entry, module="sample.domain")
        if code is None:
            assert READ_TOOL in _build(registry, Role.ANALYST, module_tools=[READ_TOOL]).names
        else:
            assert _code(_build, registry, Role.ANALYST, module_tools=[READ_TOOL]) == code


def test_a_reimported_core_contract_is_still_the_contract():
    """Core tools are compared by digest, which leaves the default effect out."""
    source = ToolRegistry()
    register_scientific_tools(source)
    registry = ToolRegistry()
    tools = [{**tool, "available": True} for tool in source.export_manifest()["tools"]]
    assert len(tools) == len(build_scientific_manifest().tools)
    _add(registry, *tools, module=SCIENTIFIC_MODULE)
    assert _build(registry, Role.ANALYST).names == ALLOWED[Role.ANALYST]


@pytest.mark.parametrize("module", ["platform", "platform.programs", "scientific.tools"])
def test_a_platform_or_core_tool_is_never_added_as_a_module_tool(module):
    registry = _registry()
    _add(registry, _entry("tessera_list_everything"), module=module)
    for name in ("tessera_list_everything", "tessera_service_lease_status", "no_such_tool"):
        found = _code(_build, registry, Role.DESIGNER, module_tools=[name])
        assert found == "tool_not_allowed"


@pytest.mark.parametrize(
    "name", ["tessera_oracle_request_draft", "tessera_campaign_logs", "stop", "sign_receipt"]
)
def test_a_module_tool_never_takes_a_reviewed_name(name):
    registry = ToolRegistry()
    _add(registry, _entry(name))
    found = _code(_build, registry, Role.DESIGNER, tools=[], module_tools=[name])
    assert found == "tool_not_allowed"


# -- a module tool's route -------------------------------------------------------------------

LAB_ROUTE = ("GET", "/lab-samples/{sample_id}")


def _routed(entry, *, served=(), module_routes=None, platform=()):
    registry = ToolRegistry(served, module_routes=module_routes)
    if platform:
        _add(registry, *platform, module="platform")
    _add(registry, entry, module="lab.robot")
    return registry


def _route_code(registry, name="lab_tool", role=Role.DESIGNER):
    return _code(_build, registry, role, tools=[], module_tools=[name])


@pytest.mark.parametrize("where", ["path", "aliases"])
@pytest.mark.parametrize(
    ("method", "served", "called"),
    [
        ("GET", "/campaigns/{id}/log", "/campaigns/{other}/log"),
        ("GET", "/campaigns/{id}/log", "/campaigns/abc/log"),
        ("GET", "/campaigns/latest/log", "/campaigns/{id}/log"),
        ("GET", "/campaigns/{id}/log", "/campaigns/abc/log/"),
        ("POST", "/campaigns/{id}/log", "/Campaigns/{id}/LOG"),
        ("POST", "/campaigns/{id}/log", "/campaigns/{rest}"),
        ("POST", "/files/{rest:path}", "/files/a/b/c"),
    ],
)
def test_a_module_tool_never_reaches_a_platform_route(where, method, served, called):
    """Neither a served route nor a platform entry, whatever the module says about itself."""
    kind = MUTATING if method == "POST" else {}
    route = {"path": called} if where == "path" else {"aliases": [called]}
    entry = _entry("lab_tool", **{**kind, **route})
    assert _route_code(_routed(entry, served=[(method, served)])) == "module_route_refused"
    platform = [_entry("tessera_other", **{**kind, "path": served})]
    assert _route_code(_routed(entry, platform=platform)) == "module_route_refused"
    # Another method is another route.
    other = "PUT" if method == "POST" else "POST"
    registry = _routed(entry, served=[(other, served)])
    assert _build(registry, Role.DESIGNER, tools=[], module_tools=["lab_tool"]).names


def test_a_critic_never_peeks_at_a_sealed_platform_route():
    sealed = _entry("tessera_sealed", path="/holdouts/{id}", data_class_out="sealed")
    registry = _registry()
    _add(registry, sealed, module="platform")
    peek = _entry("lab_peek", path="/holdouts/{holdout_id}")
    # The loader admits it: the permission is the same.
    load_module_manifest({"manifest_version": 2, "module": "lab.robot", "tools": [peek]}, registry)
    registry.register_handler("lab_peek", _handler)
    assert _route_code(registry, "lab_peek", Role.CRITIC) == "module_route_refused"
    # The host's statement does not cover a route that the platform itself declares.
    stated = {"lab.robot": [("GET", "/holdouts/{id}")]}
    registry = _routed(peek, platform=[sealed], module_routes=stated)
    assert _route_code(registry, "lab_peek", Role.CRITIC) == "module_route_refused"


@pytest.mark.parametrize("where", ["path", "aliases"])
@pytest.mark.parametrize("name", sorted(SCIENTIFIC_TOOLS))
def test_a_module_tool_never_reaches_a_core_scientific_route(name, where):
    """Registered or not, and also when the host says that the module owns the route."""
    adapter = SCIENTIFIC_TOOLS[name]
    kind = MUTATING if adapter.method == "POST" else {}
    for path in (adapter.path, re.sub(r"\{\w+\}", "abc", adapter.path) + "/"):
        route = {"path": path} if where == "path" else {"aliases": [path]}
        entry = _entry("lab_draft", **{**kind, **route})
        stated = {"lab.robot": [(adapter.method, path)]}
        for registry in (_routed(entry), _routed(entry, module_routes=stated)):
            assert _route_code(registry, "lab_draft") == "module_route_refused"
            held = RunToolset.build(registry, ["lab_draft"])
            found = _code(check_role_action, Role.DESIGNER, "lab_draft", toolset=held)
            assert found == "module_route_refused"


@pytest.mark.parametrize(
    "path",
    [
        "lab/x",
        "/",
        "/lab?x=1",
        "/lab#x",
        "/lab/%2e%2e/campaigns",
        "/lab/../campaigns",
        "/lab/./x",
        "/lab/..",
        "//lab/x",
        "/lab/x y",
        "/lab\\x",
        "/lab/x\n",
    ],
)
def test_a_module_route_is_a_plain_path(path):
    assert _route_code(_routed(_entry("lab_tool", path=path))) == "module_route_refused"


def test_a_module_keeps_the_routes_the_host_says_it_owns():
    method, path = LAB_ROUTE
    entry = _entry("lab_tool", path=path)
    own = {"module_routes": {"lab.robot": [LAB_ROUTE]}}
    near = [("GET", "/lab-samples"), ("GET", "/campaigns/{id}"), ("POST", path)]
    registry = ToolRegistry(near, **own)
    load_module_manifest({"manifest_version": 2, "module": "lab.robot", "tools": [entry]}, registry)
    for role in Role:  # served, so it needs no handler
        built = _build(registry, role, tools=[], module_tools=["lab_tool"])
        assert built.names == {"lab_tool"}
        check_role_action(role, "lab_tool", toolset=built, **_context(role))
    # Serving it is not enough, and neither is another module's statement.
    assert _route_code(_routed(entry, served=[LAB_ROUTE])) == "module_route_refused"
    others = {"lab.other": [LAB_ROUTE]}
    assert _route_code(_routed(entry, module_routes=others)) == "module_route_refused"
    with pytest.raises(ValueError, match="two modules"):
        ToolRegistry(module_routes={**others, **own["module_routes"]})


@pytest.mark.parametrize(
    ("listing", "admitted"),
    [
        ({}, True),
        ({"data_class_out": "sealed"}, False),
        ({"permission": "owner"}, False),
        ({"mcp_tool": "tessera_read_sample"}, False),
        ({"name": "tessera_read_sample"}, False),
        ({"path": "/lab-samples/{sample_id}/", "effect_class": "compute"}, False),
    ],
)
def test_the_platforms_listing_of_a_mounted_module_route(listing, admitted):
    """The platform lists every route mounted in its app under an ``api.`` name."""
    path = LAB_ROUTE[1]
    fields = {"name": "api.read_sample", "path": path, "loop_callable": False, **listing}
    walked = _entry(**fields)
    registry = _routed(
        _entry("lab_tool", path=path),
        served=[LAB_ROUTE],
        module_routes={"lab.robot": [LAB_ROUTE]},
        platform=[walked],
    )
    if admitted:
        assert _build(registry, Role.CRITIC, tools=[], module_tools=["lab_tool"]).names
    else:
        assert _route_code(registry) == "module_route_refused"


def test_a_second_name_does_not_soften_a_modules_own_route():
    registry = _routed(_entry("lab_tool", path="/lab-samples/{id}"))
    sealed = {"path": "/lab-samples/{sample_id}", "data_class_out": "sealed"}
    _add(registry, _entry("lab_sealed", **sealed), module="lab.robot")
    assert _route_code(registry) == "data_class_refused"


def test_another_modules_route_is_refused():
    registry = _routed(_entry("lab_tool", path="/lab-samples/{id}"))
    _add(registry, _entry("other_tool", path="/lab-samples/all"), module="lab.other")
    assert _route_code(registry) == "module_route_refused"


def test_routes_overlap_like_the_router_would_match():
    for called, served, meets in (
        ("/a/{x}/b", "/a/{y}/b", True),
        ("/a/{x}", "/a/b/c", True),  # x may hold an encoded slash
        ("/projects/{project_id}", "/projects/b/c", False),  # the executor fills this one
        ("/projects/{project_id}/lab/{x}", "/projects/{id}/campaigns/{y}", False),
        ("/PROJECTS/{project_id}", "/projects/{ID}", True),  # a literal's case is ignored
        ("/projects/{PROJECT_ID}", "/projects/b/c", True),  # but the caller fills all of these
        ("/projects/{Project_Id}", "/projects/b/{x}", True),
        ("/projects/x{project_id}", "/projects/b/c", True),
        ("/projects/{project_id}{x}", "/projects/b/c", True),
        ("/projects/{project_id }", "/projects/b/c", True),
        ("/projects/{project_id:path}", "/projects/b/c", True),
        ("/a/b/c", "/a/{y}", False),
        ("/a", "/a/{y}", False),
        ("/a/{x}/b", "/a/{y}/c", False),
        ("/lab/{x}", "/labs/{x}", False),
        ("/" + "{x}/" * 300, "/a/{y:path}/b", True),
    ):
        assert routes_overlap(called, served) is meets, (called, served)


@pytest.mark.parametrize("where", ["path", "aliases"])
@pytest.mark.parametrize("parameter", ["{PROJECT_ID}", "{Project_Id}"])
def test_only_the_exact_project_id_is_filled_by_the_executor(parameter, where):
    """The executor matches names by case, so the caller fills these and may hide a slash there."""

    def tool(path, **kind):
        return _entry("lab_tool", **kind, **{where: path if where == "path" else [path]})

    served = [("GET", "/vault/sealed/{x}")]
    platform = [_entry("tessera_sealed", path=served[0][1], data_class_out="sealed")]
    for role in (Role.CRITIC, Role.DESIGNER):
        peek = tool(f"/vault/{parameter}")
        assert _route_code(_routed(peek, served=served), role=role) == "module_route_refused"
        assert _route_code(_routed(peek, platform=platform), role=role) == "module_route_refused"
        # The executor's own parameter is one segment, so it cannot get that far.
        bound = _routed(tool("/vault/{project_id}"), served=served)
        assert _build(bound, role, tools=[], module_tools=["lab_tool"]).names == {"lab_tool"}
    # A core route, which is compared again when the tool is used.
    registry = _routed(tool(f"/external-oracles/{parameter}", **MUTATING))
    assert _route_code(registry) == "module_route_refused"
    held = RunToolset.build(registry, ["lab_tool"])
    found = _code(check_role_action, Role.DESIGNER, "lab_tool", toolset=held)
    assert found == "module_route_refused"


def test_a_subtask_holds_a_module_tool_only_through_its_parent():
    registry = _with_module()
    tools = {"tools": ["tessera_cascade_status"], "module_tools": [READ_TOOL]}
    parent = _build(registry, Role.ANALYST, **tools)
    child = _build(
        registry, Role.ANALYST, parent_toolset=parent, tools=[], module_tools=[READ_TOOL]
    )
    assert child.names == {READ_TOOL} and child.parent_digest == parent.catalog_digest
    default = {"parent_toolset": parent, "tools": ["tessera_cascade_status"]}
    assert _build(registry, Role.ANALYST, **default).names == {"tessera_cascade_status"}
    default["module_tools"] = [SUBMIT_TOOL]
    assert _code(_build, registry, Role.ANALYST, **default) == "tool_not_allowed"


def test_a_module_action_needs_the_toolset_that_holds_it():
    registry = _with_module()
    held = _build(registry, Role.ANALYST, module_tools=[SUBMIT_TOOL])
    check_role_action(Role.ANALYST, SUBMIT_TOOL, toolset=held)
    assert _code(check_role_action, Role.ANALYST, SUBMIT_TOOL) == "tool_not_allowed"
    assert _code(check_role_action, Role.ANALYST, READ_TOOL, toolset=held) == "tool_not_allowed"
    # Another role's toolset does not lend the critic a tool that changes something.
    found = _code(check_role_action, Role.CRITIC, SUBMIT_TOOL, toolset=held, **SEPARATE)
    assert found == "role_read_only"
    # A platform tool outside the profile stays refused even if the run somehow holds it.
    _add(registry, _entry("tessera_list_everything"), module="platform")
    wide = RunToolset.build(registry, ["tessera_list_everything"])
    found = _code(check_role_action, Role.ANALYST, "tessera_list_everything", toolset=wide)
    assert found == "tool_not_allowed"


# -- the critic -----------------------------------------------------------------------------


def test_a_separate_critic_is_allowed():
    check_critic_separation(CRITIC, DESIGNER)
    assert build_role_toolset(_registry(), "critic", **SEPARATE).names == ALLOWED[Role.CRITIC]


@pytest.mark.parametrize(
    ("critic", "code"),
    [
        (RoleRunContext("designer-1", "run-c", "root-c"), "critic_is_designer"),
        (RoleRunContext("critic-1", "run-d", "root-c"), "critic_in_designer_run_tree"),
        (RoleRunContext("critic-1", "run-c", "root-d"), "critic_in_designer_run_tree"),
        # The designer is the critic's root (its ancestor), or the critic is the designer's.
        (RoleRunContext("critic-1", "run-c", "run-d"), "critic_in_designer_run_tree"),
        (RoleRunContext("critic-1", "root-d", "root-d"), "critic_in_designer_run_tree"),
        (RoleRunContext("critic-1", "run-d-child", "root-c"), "critic_in_designer_run_tree"),
        (
            RoleRunContext("critic-1", "run-c", "root-c", {"run-d-child"}),
            "critic_in_designer_run_tree",
        ),
    ],
)
def test_a_critic_that_shares_an_identity_is_refused(critic, code):
    assert _code(check_critic_separation, critic, DESIGNER) == code
    kwargs = {"run": critic, "reviews": DESIGNER}
    assert _code(build_role_toolset, _registry(), Role.CRITIC, **kwargs) == code
    assert _code(check_role_action, Role.CRITIC, "tessera_cascade_status", **kwargs) == code


UNDETERMINABLE = [
    None,
    {"principal_id": "p", "run_id": "r", "root_run_id": "r"},  # a payload, not a server record
    RoleRunContext(None, "run-x", "root-x"),
    RoleRunContext("", "run-x", "root-x"),
    RoleRunContext("  ", "run-x", "root-x"),
    RoleRunContext("designer-1 ", "run-x", "root-x"),
    RoleRunContext("other-1"),
    RoleRunContext("other-1", None, "root-x"),
    RoleRunContext("other-1", "run-x", None),
    RoleRunContext("other-1", "", "root-x"),
    RoleRunContext("other-1", "run-x", "not a run id"),
    RoleRunContext("other-1", "run-x", "root-x", {""}),
    RoleRunContext("other-1", "run-x", "root-x", "run-d"),
    RoleRunContext("other-1", "run-x", "root-x", None),
    *(
        RoleRunContext("other-1", "run-x", "root-x", raw)
        for raw in ("", b"", bytearray(), memoryview(b""))
    ),
    RoleRunContext("other-1", run_tree_ids=b"", outside_agent_run=True),
    RoleRunContext("other-1", "run-x", "root-x", outside_agent_run=True),
    RoleRunContext("other-1", run_tree_ids={"run-x"}, outside_agent_run=True),
]


@pytest.mark.parametrize("unknown", UNDETERMINABLE)
def test_an_unknown_identity_never_counts_as_separate(unknown):
    critic = "critic_separation_undeterminable"
    assert _code(check_critic_separation, unknown, DESIGNER) == critic
    assert _code(check_critic_separation, CRITIC, unknown) == critic
    signer = "signer_identity_undeterminable"
    known = {"registered_signers": {"designer-1", "critic-1", "other-1", "p"}}
    assert _code(check_receipt_signer_allowed, unknown, DESIGNER, **known) == signer
    assert _code(check_receipt_signer_allowed, CRITIC, unknown, **known) == signer


def test_a_critic_and_its_designer_are_both_agent_runs():
    outside = RoleRunContext("person-1", outside_agent_run=True)
    code = "critic_separation_undeterminable"
    assert _code(check_critic_separation, outside, DESIGNER) == code
    assert _code(check_critic_separation, CRITIC, outside) == code


def test_a_critic_toolset_is_never_built_without_the_check():
    code = "critic_separation_undeterminable"
    assert _code(build_role_toolset, _registry(), Role.CRITIC) == code
    assert _code(build_role_toolset, _registry(), Role.CRITIC, run=CRITIC) == code
    assert _code(check_role_action, Role.CRITIC, "tessera_cascade_status") == code


# -- the physical-trial planner -------------------------------------------------------------

PROPOSER = RoleRunContext("planner-1", "run-p", "root-p", {"run-p-child"})
LAB = RoleRunContext("lab-1", outside_agent_run=True)


def test_a_distinct_registered_signer_is_allowed():
    lab_run = RoleRunContext("lab-1", "run-l", "root-l")
    for signer in (LAB, lab_run):
        check_receipt_signer_allowed(signer, PROPOSER, registered_signers={"lab-1"})
    for registered in ((), {"lab-2"}):
        found = _code(check_receipt_signer_allowed, LAB, PROPOSER, registered_signers=registered)
        assert found == "signer_not_registered"


@pytest.mark.parametrize(
    "registered",
    [None, "", "lab-1", b"", b"lab-1", bytearray(), memoryview(b""), 3, [None, "lab-1"]],
)
def test_an_unreadable_signer_registry_never_passes(registered):
    code = "signer_registry_undeterminable"
    found = _code(check_receipt_signer_allowed, LAB, PROPOSER, registered_signers=registered)
    assert found == code
    assert code in SCIENTIFIC_TOOLS["tessera_oracle_receipt_append"].entry().refusal_codes


def test_the_signer_registry_cannot_be_left_out():
    with pytest.raises(TypeError, match="registered_signers"):
        check_receipt_signer_allowed(LAB, PROPOSER)


@pytest.mark.parametrize(
    ("signer", "code"),
    [
        (RoleRunContext("planner-1", outside_agent_run=True), "signer_is_proposer"),
        (RoleRunContext("planner-1", "run-l", "root-l"), "signer_is_proposer"),
        (RoleRunContext("lab-1", "run-p", "root-l"), "signer_in_proposer_run_tree"),
        (RoleRunContext("lab-1", "run-l", "root-p"), "signer_in_proposer_run_tree"),
        (RoleRunContext("lab-1", "run-p-child", "root-l"), "signer_in_proposer_run_tree"),
        (RoleRunContext("lab-1", "run-l", "root-l", {"run-p"}), "signer_in_proposer_run_tree"),
    ],
)
def test_a_proposer_and_its_run_tree_never_sign(signer, code):
    found = _code(
        check_receipt_signer_allowed, signer, PROPOSER, registered_signers={signer.principal_id}
    )
    assert found == code
    assert code in SCIENTIFIC_TOOLS["tessera_oracle_receipt_append"].entry().refusal_codes


def test_a_repeated_trial_is_refused_however_it_is_reworded():
    draft = "tessera_oracle_request_draft"
    prior = oracle_trial_fingerprints(DRAFT)
    check_trial_not_repeated(DRAFT, ())
    check_role_action(Role.PHYSICAL_TRIAL_PLANNER, draft, payload=DRAFT, prior_fingerprints=())
    reworded = {**DRAFT, "oracle_id": "oracle-2"}
    reworded["justification"] = {**DRAFT["justification"], "failure_plan": "Another plan."}
    overlapping = {**DRAFT, "item_digests": [C, A]}
    for payload in (DRAFT, reworded, overlapping):
        assert _code(check_trial_not_repeated, payload, prior) == "trial_repeated"
        kwargs = {"payload": payload, "prior_fingerprints": prior}
        found = _code(check_role_action, Role.PHYSICAL_TRIAL_PLANNER, draft, **kwargs)
        assert found == "trial_repeated"
    check_trial_not_repeated({**DRAFT, "protocol_digest": D}, prior)
    check_trial_not_repeated({**DRAFT, "item_digests": [C]}, prior)


@pytest.mark.parametrize(
    "prior", [None, "", A, b"", b"x", bytearray(), memoryview(b""), ["not a digest"], [None], 3]
)
def test_an_unreadable_trial_history_is_refused(prior):
    code = "trial_history_undeterminable"
    assert _code(check_trial_not_repeated, DRAFT, prior) == code
    assert code in SCIENTIFIC_TOOLS["tessera_oracle_request_draft"].entry().refusal_codes


def test_an_incomplete_draft_is_refused_without_repeating_it():
    unjustified = {key: value for key, value in DRAFT.items() if key != "justification"}
    for payload in (None, {}, unjustified):
        assert _code(check_trial_not_repeated, payload, ()) == "invalid_request"
    with pytest.raises(ToolRefused) as refused:
        check_trial_not_repeated({**DRAFT, "oracle_id": "private value"}, ())
    assert "private value" not in refused.value.detail


# -- the page -------------------------------------------------------------------------------


def _returned_codes(module):
    """Every code the module gives a refusal, including both sides of a conditional."""
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    found = set()
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name) or not call.args:
            continue
        if call.func.id not in ("Refusal", "ToolRefused", "ToolForbidden"):
            continue
        code = call.args[0]
        for side in (code.body, code.orelse) if isinstance(code, ast.IfExp) else (code,):
            assert isinstance(side, ast.Constant), ast.unparse(call)  # else this test misses it
            found.add(side.value)
    return found


def test_the_page_lists_exactly_the_codes_the_two_modules_use():
    returned = _returned_codes(roles_module) | _returned_codes(tools_module)
    assert {"oracle_justification_missing", "output_invalid", "role_unknown"} <= returned
    declared = {code for a in SCIENTIFIC_TOOLS.values() for code in a.entry().refusal_codes}
    section = DOC.read_text(encoding="utf-8").split("\n## Refusal codes\n")[1].split("\n## ")[0]
    listed = re.findall(r"^\| `([a-z_]+)` \|", section, re.M)
    assert len(set(listed)) == len(listed)
    # ``tool_unavailable`` comes from the registry when it builds the toolset.
    assert set(listed) == returned | declared | {"tool_unavailable"}


def test_the_page_lists_each_roles_tools():
    text = DOC.read_text(encoding="utf-8")
    held = {role: set() for role in Role}
    columns = list(Role)
    for name, cells in re.findall(r"^\| `(tessera_\w+)` \|((?: (?:yes|no) \|){5})$", text, re.M):
        for role, cell in zip(columns, re.findall(r"yes|no", cells), strict=True):
            if cell == "yes":
                held[role].add(name)
    assert held == ALLOWED
    for name in SCIENTIFIC_TOOLS:
        assert f"`{name}`" in text
