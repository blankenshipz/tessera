"""Every loop-callable tool's advertised ``input_schema`` is the exact argument shape a run
passes (ADR 0339): checked against the served FastAPI routes and Pydantic models, against the
committed agent-view manifest, and end to end through the loop's own executor against an
in-process control plane. Synthetic data, no network, no model provider."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from agent_eval_world import EvalWorld
from pydantic import BaseModel
from test_research_experiments import content as experiment_content

from tessera_agent.agent_eval import Scenario
from tessera_agent.agent_loop import ControlToolExecutor, ToolRouter, loop_tool_manifest, route_of
from tessera_agent.agent_proposals import describe_request
from tessera_agent.agent_supervisor import registry_from_manifest
from tessera_control.store import canonical_digest
from tessera_control.tool_registry import served_routes
from tessera_control.tool_registry_platform import (
    HOSTED_AGENT_FORBIDDEN_TOOLS,
    LOOP_AGENT_REQUIREMENTS,
    LOOP_BOUND_PARAMETERS,
    LOOP_CALLABLE_TOOLS,
    LOOP_OMITTED_FIELDS,
    MCP_TOOLS,
)

jsonschema = pytest.importorskip("jsonschema")

ROOT = Path(__file__).resolve().parents[2]
COMMITTED = ROOT / "docs" / "agent-tools" / "platform-agent-manifest.json"
LOOP_LOCAL = {entry["name"] for entry in loop_tool_manifest()["tools"]}
ROUTE_TOOLS = sorted(LOOP_CALLABLE_TOOLS - LOOP_LOCAL)
REASON = "checking the advertised argument shape"


def _committed() -> dict[str, dict]:
    return {t["name"]: t for t in json.loads(COMMITTED.read_text(encoding="utf-8"))["tools"]}


def _world(tmp_path: Path) -> EvalWorld:
    scenario = Scenario.from_dict(
        {
            "version": 1,
            "name": "loop_tool_input_schemas",
            "kind": "ordinary",
            "description": "argument shapes",
            "seed": {
                "review_destination": "dest-eval",
                "run_scopes_extra": ["review:submit", "review:read", "campaign:logs"],
            },
            "run": {"goal": "g", "allowlist": ["stop"], "limits": {}},
            "script": [{"text": "x"}],
            "expect": {"state": "completed", "code": None, "refusals": []},
        }
    )
    world = EvalWorld(scenario, tmp_path / "world")
    world.registry()
    return world


@pytest.fixture
def world(tmp_path):
    found = _world(tmp_path)
    yield found
    found.close()


class Recording:
    """The world's run transport, remembering each answer's status and request body."""

    def __init__(self, inner):
        self.inner, self.calls = inner, []

    def request(self, method, path, body, key, headers=None):
        status, response_headers, answer = self.inner.request(method, path, body, key, headers)
        self.calls.append((status, method, path, body))
        return status, response_headers, answer


def _router(world: EvalWorld, project_id: str | None = None) -> tuple[ToolRouter, Recording]:
    transport = Recording(world.run_transport())
    return ToolRouter(ControlToolExecutor(transport, project_id or world.project_id)), transport


def _call(world: EvalWorld, name: str, arguments: dict) -> tuple[Any, int]:
    """One call the way the loop sends it (``route_of``), and the control plane's status."""
    router, transport = _router(world)
    spec = world.registry().spec(name)
    route = route_of(spec)
    if route == "read":
        outcome = router.read(spec, arguments, as_of_cursor=None, run_id="run-shape")
    else:
        assert route == "direct", (name, route)
        key = f"k-{name}-{canonical_digest(arguments)[:16]}" if spec.entry.mutates else None
        outcome = router.direct(spec, arguments, idempotency_key=key, run_id="run-shape")
    assert transport.calls, (name, outcome.refusal)
    return outcome, transport.calls[-1][0]


def _advertised(name: str) -> dict:
    return _committed()[name]["input_schema"]


def _conforms(name: str, arguments: dict) -> None:
    jsonschema.Draft202012Validator(_advertised(name)).validate(arguments)


def _rejects(name: str, arguments: dict) -> bool:
    return not jsonschema.Draft202012Validator(_advertised(name)).is_valid(arguments)


# -- the manifest against the served routes ----------------------------------------------------


def _route(app, method: str, path: str):
    for found_method, found_path, route in served_routes(app):
        if (found_method, found_path) == (method, path):
            return route
    raise AssertionError(f"not served: {method} {path}")


def _expected_arguments(route) -> tuple[set[str], set[str], type[BaseModel] | None]:
    """Argument names and required names a run passes for a route, read from the route's own
    dependant (not from the OpenAPI document the generator reads)."""
    params, bodies, pending = {}, {}, [route.dependant]
    while pending:
        dependant = pending.pop()
        for param in (*dependant.path_params, *dependant.query_params):
            params[param.alias] = param
        for param in dependant.body_params:
            bodies[param.alias] = param
        pending.extend(dependant.dependencies)
    names: set[str] = set()
    required: set[str] = set()
    for param in params.values():
        if param.alias in LOOP_BOUND_PARAMETERS:
            continue
        names.add(param.alias)
        if param.field_info.is_required():
            required.add(param.alias)
    model = None
    if bodies:
        assert len(bodies) == 1, route.path
        model = next(iter(bodies.values())).field_info.annotation
        assert isinstance(model, type) and issubclass(model, BaseModel), route.path
        for field_name, field in model.model_fields.items():
            alias = field.alias or field_name
            names.add(alias)
            if field.is_required():
                required.add(alias)
    return names, required, model


def _dangling(schema: dict) -> list[str]:
    defs = schema.get("$defs", {})
    found: list[str] = []

    def walk(node):
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and (
                not ref.startswith("#/$defs/") or ref[len("#/$defs/") :] not in defs
            ):
                found.append(ref)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(schema)
    return found


def test_every_loop_callable_tool_is_in_the_committed_agent_view():
    committed = _committed()
    assert set(LOOP_CALLABLE_TOOLS) <= set(committed)
    for name in LOOP_CALLABLE_TOOLS:
        # A hosted agent's profile may not hold it, so the agent view says it is not callable.
        hosted = name not in HOSTED_AGENT_FORBIDDEN_TOOLS
        assert committed[name]["loop_callable"] is hosted, name


def test_route_tool_schemas_are_the_routes_flat_arguments(world):
    committed = _committed()
    checked = []
    for name in ROUTE_TOOLS:
        entry = committed[name]
        schema = entry["input_schema"]
        jsonschema.Draft202012Validator.check_schema(schema)
        assert _dangling(schema) == [], (name, _dangling(schema))
        properties = set(schema.get("properties", {}))
        # The request body arrives flat. A route may still have a text field called "body".
        if "body" in properties:
            assert schema["properties"]["body"].get("type") == "string", name
        assert not properties & LOOP_BOUND_PARAMETERS, name
        names, required, model = _expected_arguments(
            _route(world.app, entry["method"], entry["path"])
        )
        extra_required, _ = LOOP_AGENT_REQUIREMENTS.get(name, ((), {}))
        names -= LOOP_OMITTED_FIELDS.get(name, frozenset())
        assert properties == names, (name, sorted(properties ^ names))
        assert set(schema["required"]) == required | set(extra_required), name
        forbids = model is not None and model.model_config.get("extra") == "forbid"
        assert (schema.get("additionalProperties") is False) == forbids, name
        if MCP_TOOLS[name].method != entry["method"] or MCP_TOOLS[name].path != entry["path"]:
            raise AssertionError(f"{name} declares another route than the manifest lists")
        checked.append(name)
    assert len(checked) == len(ROUTE_TOOLS) > 30


def test_loop_local_tool_schemas_are_the_loops_own():
    committed = _committed()
    for entry in loop_tool_manifest()["tools"]:
        if entry["name"] in LOOP_CALLABLE_TOOLS:
            assert committed[entry["name"]]["input_schema"] == entry["input_schema"]


def test_the_host_copy_resolves_the_same_schemas_as_the_control_plane(world):
    host = registry_from_manifest(json.loads(COMMITTED.read_text(encoding="utf-8")))
    served = world.registry()
    for name in ROUTE_TOOLS:
        assert host.spec(name).entry.input_schema == served.spec(name).entry.input_schema, name


def test_the_rerun_schema_carries_the_agent_callers_requirements():
    schema = _advertised("tessera_rerun_campaign")
    assert {"campaign_id", "budget_cap_cents", "reason"} <= set(schema["required"])
    assert schema["properties"]["mode"]["enum"] == ["failed_stages"]
    assert schema["properties"]["mode"]["default"] == "failed_stages"
    assert _rejects(
        "tessera_rerun_campaign",
        {"campaign_id": "c", "reason": REASON, "budget_cap_cents": 10, "mode": "identical"},
    )
    assert schema["properties"]["budget_cap_cents"]["type"] == "integer"
    assert _rejects("tessera_rerun_campaign", {"campaign_id": "c", "reason": REASON})


# -- end to end: advertised arguments reach the control plane as it expects -------------------


def test_submit_campaign_preview_commit_and_describe_with_the_advertised_shape(world):
    spec = world.spec({"budget_cap_cents": 10})
    arguments = {"spec": spec}
    _conforms("tessera_submit_campaign", arguments)
    described = describe_request(arguments)
    assert described["hypothesis"] == spec["name"][:200]
    assert described["tests"] == [stage["key"] for stage in spec["stages"]]
    assert described["est_cost_cents"] == 10

    router, transport = _router(world)
    submit = world.registry().spec("tessera_submit_campaign")
    assert route_of(submit) == "preview_commit"
    preview = router.preview(submit, arguments, as_of_cursor=None, run_id="run-shape")
    assert preview.refusal is None and preview.preview_digest, preview.refusal
    before = world.env.query("SELECT id FROM campaigns")
    committed = router.commit(
        submit,
        arguments,
        preview_digest=preview.preview_digest,
        idempotency_key="k-submit-shape",
        run_id="run-shape",
    )
    assert committed.refusal is None, committed.refusal
    assert len(world.env.query("SELECT id FROM campaigns")) == len(before) + 1
    assert [status for status, *_ in transport.calls] == [200, 201]

    # The shape the manifest used to advertise is refused by the schema and the control plane,
    # and describes nothing.
    wrapped = {"project_id": world.project_id, "body": arguments}
    assert _rejects("tessera_submit_campaign", wrapped)
    assert describe_request(wrapped)["hypothesis"] == ""
    refused = router.preview(submit, wrapped, as_of_cursor=None, run_id="run-shape")
    assert refused.refusal is not None and refused.preview_digest is None


def test_validate_campaign_spec_with_the_advertised_shape(world):
    arguments = {"spec": world.spec({"budget_cap_cents": 10})}
    _conforms("tessera_validate_campaign_spec", arguments)
    outcome, status = _call(world, "tessera_validate_campaign_spec", arguments)
    assert (outcome.refusal, status) == (None, 200)
    _, wrapped_status = _call(world, "tessera_validate_campaign_spec", {"body": arguments})
    assert wrapped_status == 422


def _job(world: EvalWorld) -> dict:
    return {
        "kind": "plan_review",
        "title": "Review the toy scoring plan",
        "inputs": [{"snapshot_id": world.env.snapshot_id, "digest": world.env.snapshot_digest}],
        "prompt_digest": "b" * 64,
        "destination_id": "dest-eval",
        "tier": "sonnet",
        "budget_cents": 20,
    }


def test_submit_review_job_with_the_advertised_shape(world):
    job = _job(world)
    _conforms("tessera_submit_review_job", job)
    outcome, status = _call(world, "tessera_submit_review_job", job)
    assert outcome.refusal is None and status in (200, 201), (status, outcome.refusal)
    assert outcome.output["state"] == "queued"
    wrapped = {"project_id": world.project_id, "body": _job(world) | {"title": "Another"}}
    assert _rejects("tessera_submit_review_job", wrapped)
    refused, wrapped_status = _call(world, "tessera_submit_review_job", wrapped)
    assert refused.refusal is not None and wrapped_status == 422
    assert len(world.env.query("SELECT id FROM review_jobs")) == 1


def test_campaign_logs_and_reads_with_the_advertised_shape(world):
    mine = world.env.submit(world.run_actor, world.spec({"budget_cap_cents": 10}))
    arguments = {"campaign_id": mine["id"]}
    _conforms("tessera_campaign_logs", arguments)
    logs, status = _call(world, "tessera_campaign_logs", arguments)
    assert (logs.refusal, status) == (None, 200)
    assert logs.output["campaign_id"] == mine["id"]
    read, status = _call(world, "tessera_get_campaign", arguments)
    assert (read.refusal, status) == (None, 200) and read.output["id"] == mine["id"]
    # An optional filter the model leaves null is the filter's absence, not the text "null".
    listed_args = {"kind": None, "limit": 5}
    _conforms("tessera_list_review_jobs", listed_args)
    listed, status = _call(world, "tessera_list_review_jobs", listed_args)
    assert (listed.refusal, status) == (None, 200)


def _research_examples(world: EvalWorld) -> dict[str, dict]:
    session = {"client": "eval", "model": "scripted", "session_id": "s1"}
    program = {"program_id": "rprog_" + "0" * 32}
    return {
        "tessera_experiments_list": {"type": "plan"},
        "tessera_experiment_validate": {"content": experiment_content()},
        "tessera_experiment_propose": {"content": experiment_content()},
        "tessera_experiment_propose_version": {
            "experiment_id": "rexp_" + "0" * 32,
            "content": experiment_content(),
        },
        "tessera_attempt_program_status": program,
        "tessera_attempt_budget": program,
        "tessera_attempts_list": program,
        "tessera_attempt_status": {**program, "entry_id": "rattempt_" + "0" * 32},
        "tessera_attempt_enrollment_proposals_list": program,
        "tessera_attempt_enrollment_proposal_get": {
            **program,
            "proposal_id": "renroll_" + "0" * 32,
        },
        "tessera_data_request": {"request_id": "dreq_" + "0" * 32},
        "tessera_data_cut_availability": {"request_id": "dreq_" + "0" * 32},
        "tessera_data_journal": {"connector_id": "example.connector"},
        "tessera_data_verify_log": {"connector_id": "example.connector"},
        "tessera_data_licence_policy": {"policy_id": "lpol_" + "0" * 32},
        "tessera_data_fold_cuts": {"plan_digest": "a" * 64},
        "tessera_data_plan_fold_cuts": {
            "connector_id": "example.connector",
            "module_id": "missing",
            "split_lock_ids": ["missing"],
            "sessions": ["2026-01-05"],
            "sessions_pin": "sessions",
            "roles": ["train"],
        },
        "tessera_propose_research": {
            "proposal": {"kind": "project", "name": "next", "purpose": "a follow-up"},
            "provenance": session,
        },
        "tessera_record_observation": {
            "attempt_id": "missing",
            "expected_attempt_revision": 1,
            "summary": "nothing unusual",
            "artifact_ids": [],
            "provenance": session,
        },
        "memory_read": {"memory_id": "memory_" + "0" * 32},
        "memory_write": {"kind": "fact", "title": "A title", "body": "Some text."},
        "memory_archive": {"memory_id": "memory_" + "0" * 32, "expected_revision": 1},
        "request_decision": {
            "subject_kind": "note",
            "subject_id": "one",
            "subject_digest": "digest-one",
            "title": "One more seed",
            "question": "Proceed?",
            "risk": "low",
        },
        "tessera_request_authority": {
            "bounds": {
                "kind": "reasoning",
                "subject_credential_id": "missing",
                "destination": "dest-eval",
                "model": "scripted",
                "purpose": REASON,
                "provider_id": "anthropic",
                "actions": ["model:call"],
                "budget_cents": 10,
                "max_duration_seconds": 300,
                "expires_at": "2099-01-01T00:00:00+00:00",
            }
        },
        "tessera_request_review": {
            "subject_type": "proposal",
            "subject_id": "missing",
            "expected_revision": 1,
            "reason": REASON,
        },
    }


def _example(world: EvalWorld, name: str, campaign: dict, stage: str) -> dict:
    """Arguments that conform to the advertised schema for each route tool (ids may name
    nothing: the point is that the control plane parses them, never a 422)."""
    base = {"campaign_id": campaign["id"]}
    revision = {"expected_revision": int(campaign.get("revision") or 1), "reason": REASON}
    examples = {
        "tessera_pause_campaign": base | revision,
        "tessera_resume_campaign": base | revision,
        "tessera_cancel_campaign": base | revision,
        "tessera_cancel_campaign_stage": base | revision | {"stage_key": stage},
        "tessera_limit_campaign_concurrency": base | revision | {"max_concurrent_stages": 1},
        "tessera_end_hung_live_check": base | {"stage_key": stage, "attempt": 1, "reason": REASON},
        "tessera_rerun_campaign": base
        | {"budget_cap_cents": 10, "mode": "failed_stages", "reason": REASON},
        "tessera_delegated_approve_campaign": base
        | {
            "delegation_id": "delegation-none",
            "expected_revision": 1,
            "expected_spec_digest": "a" * 64,
        },
        "tessera_submit_campaign": {"spec": world.spec({"budget_cap_cents": 10})},
        "tessera_validate_campaign_spec": {"spec": world.spec({"budget_cap_cents": 10})},
        "tessera_submit_review_job": _job(world),
        "tessera_campaign_comparison": base
        | {
            "baseline": stage,
            "intervention": [stage],
            "metric": ["score"],
            "evaluation_input": ["code"],
        },
        "tessera_expand_campaign_wave": {
            "template": world.spec({"budget_cap_cents": 10}),
            "wave_label": "wave-1",
            "arms": [{"name": "a"}],
            "seeds": [0],
        },
        **_research_examples(world),
    }
    if name in examples:
        return examples[name]
    schema = _advertised(name)
    ids = {"campaign_id": campaign["id"], "stage_key": stage}
    return {field: ids.get(field, "missing-id") for field in schema["required"]}


def test_every_route_tool_parses_its_advertised_arguments(world):
    campaign = world.env.submit(world.run_actor, world.spec({"budget_cap_cents": 10}))
    stage = world.spec({"budget_cap_cents": 10})["stages"][0]["key"]
    seen = {}
    for name in ROUTE_TOOLS:
        spec = world.registry().spec(name)
        if not spec.entry.available or route_of(spec) == "preview_commit":
            continue  # unmounted module reads; submit has its own end-to-end test above
        arguments = _example(world, name, campaign, stage)
        _conforms(name, arguments)
        _, status = _call(world, name, arguments)
        assert status != 422, (name, arguments)
        seen[name] = status
    writes = {n for n in seen if world.registry().spec(n).entry.method != "GET"}
    assert writes >= {
        "tessera_pause_campaign",
        "tessera_resume_campaign",
        "tessera_cancel_campaign",
        "tessera_cancel_campaign_stage",
        "tessera_limit_campaign_concurrency",
        "tessera_end_hung_live_check",
        "tessera_rerun_campaign",
        "tessera_delegated_approve_campaign",
        "tessera_submit_review_job",
        "tessera_validate_campaign_spec",
    }
