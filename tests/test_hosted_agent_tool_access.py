"""Which control-plane tools a hosted agent may be given, and that each one works for it.

The catalog half checks the registry: every tool in ``EXPOSED`` is loop-callable, served and
described by an output schema, and nothing that judges, decides, locks, or belongs to the owner
or an operator is. The calls half runs the real control app on loopback HTTP and calls each tool
as an *enrolled agent* (never the owner) with only its required arguments, over both paths an
agent has: ``ControlToolExecutor``, which the hosted loop uses, and the MCP server.
"""

# ruff: noqa: F811
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp_required import require_mcp

require_mcp()

import test_fold_cut_builder as folds  # noqa: E402
from test_agent_authority import admit_payload, post, prepared  # noqa: E402, F401
from test_anthropic_runtime_integration import private  # noqa: E402
from test_platform_agent_mcp_e2e import DESTINATION, guard, world  # noqa: E402, F401
from test_research_experiments import content as experiment_content  # noqa: E402

from tessera_agent.agent_loop import ControlToolExecutor, ToolRouter, route_of  # noqa: E402
from tessera_agent.agent_policy import AgentPolicy, sealed_refusal  # noqa: E402
from tessera_agent.agent_supervisor import (  # noqa: E402
    HttpControlTransport,
    ToolsetRefused,
    check_toolset,
    registry_from_manifest,
)
from tessera_control import tool_refusals  # noqa: E402
from tessera_control.api import create_app  # noqa: E402
from tessera_control.approval_trust import DESKTOP_OWNER_LABEL  # noqa: E402
from tessera_control.store import initialize_state  # noqa: E402
from tessera_control.tool_registry import (  # noqa: E402
    RunToolset,
    ToolForbidden,
    ToolRefused,
    platform_registry,
)
from tessera_control.tool_registry_platform import (  # noqa: E402
    LOOP_CALLABLE_TOOLS,
    MCP_TOOLS,
    OUTPUT_SCHEMAS,
    operator_flag_tools,
)

COMMITTED = Path(__file__).resolve().parents[1] / "docs/agent-tools/platform-agent-manifest.json"

EXPOSED = frozenset(
    """
    tessera_experiments_list tessera_experiment_status tessera_experiment_schema
    tessera_experiment_validate tessera_experiment_propose tessera_experiment_propose_version
    tessera_attempt_programs_list tessera_attempt_program_status tessera_attempt_budget
    tessera_attempts_list tessera_attempt_status tessera_attempt_enrollment_proposals_list
    tessera_attempt_enrollment_proposal_get tessera_attempt_split_binding
    tessera_campaign_retries tessera_list_stuck_campaigns tessera_read_generated_output
    tessera_data_connectors tessera_data_storage tessera_data_requests tessera_data_request
    tessera_data_journal tessera_data_verify_log tessera_data_cut_availability
    tessera_data_snapshot_availability tessera_data_plan_fold_cuts
    tessera_data_fold_cuts tessera_data_licence_policies tessera_data_licence_policy
    tessera_propose_research tessera_list_research_proposals tessera_record_observation
    tessera_request_review
    tessera_request_authority tessera_delegation_escalations tessera_unattended_authority
    """.split()
)

# Called and checked by test_agent_memory_tools.py.
MEMORY_TOOLS = frozenset(name for name, decl in MCP_TOOLS.items() if decl.group == "memory_tools")

# Reads that could show an agent held-out rows or results, or that its host always refuses, and
# the availability dry run, which fails on a version 1 campaign spec.
WITHHELD_READS = frozenset(
    {
        "tessera_data_cut_export",
        "tessera_data_availability_check",
        "tessera_data_sealed_windows",
        "tessera_attempt_score_compute",
        "tessera_attempt_score_computes_list",
        "tessera_attempt_score_status",
        "tessera_attempt_scores_list",
    }
)
# Tools that judge, decide, lock or withdraw, that write to the ledger, or that skip a host cap.
NEVER = frozenset(
    {
        "tessera_experiment_judge",
        "tessera_submit_campaign_wave",
        "tessera_experiment_delegated_decision",
        "tessera_experiment_lock_commit",
        "tessera_experiment_lock_preview",
        "tessera_experiment_version_withdraw",
        "tessera_attempt_enroll_propose",
        "tessera_attempt_score_propose",
        "tessera_data_withdraw",
        "tessera_data_withdraw_licence_policy",
        *(name for name in MCP_TOOLS if name.startswith("tessera_data_propose_")),
    }
)
OWNER_TOOLS = frozenset(name for name, decl in MCP_TOOLS.items() if decl.permission == "owner")


@pytest.fixture(scope="module")
def registry(tmp_path_factory):
    state = tmp_path_factory.mktemp("access") / "state"
    initialize_state(state)
    return platform_registry(create_app(state))


@pytest.fixture(scope="module")
def host_registry():
    """The registry an agent host builds from the operator's copy of the manifest."""
    return registry_from_manifest(json.loads(COMMITTED.read_text(encoding="utf-8")))


# -- the catalog -------------------------------------------------------------------------------


def _describes_an_object(schema, defs) -> bool:
    """Whether the schema names fields, itself or in every branch (not just "some object")."""
    if "$ref" in schema:
        return _describes_an_object(defs[schema["$ref"].rsplit("/", 1)[1]], defs)
    if "anyOf" in schema:
        return any(_describes_an_object(branch, defs) for branch in schema["anyOf"])
    return bool(schema.get("properties"))


def test_every_exposed_tool_is_callable_served_and_has_an_output_schema(registry):
    assert EXPOSED <= LOOP_CALLABLE_TOOLS
    defs = registry.export_manifest()["$defs"]
    for name in sorted(EXPOSED):
        entry = registry.spec(name).entry
        assert entry.loop_callable and entry.available, name
        assert registry.serves(entry.method, entry.path), name
        assert entry.permission in ("read", "propose"), name
        assert entry.output_schema and _describes_an_object(entry.output_schema, defs), name
        assert not entry.mutates or entry.idempotency_key_required, name
    assert OUTPUT_SCHEMAS.keys() <= EXPOSED | MEMORY_TOOLS


def test_the_public_page_lists_every_exposed_tool_and_every_advice():
    page = (COMMITTED.parent / "tool-access-and-refusals.md").read_text(encoding="utf-8")
    given = page.split("## What a hosted agent can be given")[1].split("\n## ")[0]
    assert EXPOSED == {
        name
        for row in re.findall(r"^\|.*", given, re.M)
        for name in re.findall(r"`(tessera_\w+)`", row)
    }
    for code, given_advice in tool_refusals._CODE_ADVICE.items():
        assert f"| `{code}`" in page and given_advice.next_step in page, code
    for status, code in tool_refusals.STATUS_CODES.items():
        advice = tool_refusals.advice(code, status).next_step
        assert f"| {status} | `{code}` |" in page and advice in page, code


def test_a_declared_response_model_is_never_replaced(registry):
    for name in EXPOSED - OUTPUT_SCHEMAS.keys():
        assert "$defs" in json.dumps(registry.spec(name).entry.output_schema), name
    for name, schema in OUTPUT_SCHEMAS.items():
        assert registry.spec(name).entry.output_schema == schema, name


def test_what_a_hosted_agent_never_holds(registry):
    assert len(OWNER_TOOLS) == 24
    unserved = {
        spec.entry.mcp_tool
        for spec in registry.specs().values()
        if spec.entry.mcp_tool and not spec.entry.available
    }
    never = NEVER | OWNER_TOOLS | WITHHELD_READS | operator_flag_tools()
    assert never <= MCP_TOOLS.keys()
    assert not (never | unserved) & LOOP_CALLABLE_TOOLS
    for name in sorted(never):
        assert registry.spec(name).entry.loop_callable is False, name
        with pytest.raises((ToolRefused, ToolForbidden)) as refused:
            RunToolset.build(registry, ["tessera_status", name])
        code = "owner_only" if name in OWNER_TOOLS else "tool_not_allowed"
        assert refused.value.code == code, name


def test_the_hosts_own_policy_refuses_no_exposed_tool_and_every_score_or_seal_read():
    policy = AgentPolicy.from_dict({"version": 1, "agent": "a", "project_id": "p", "caps": {}})
    assert [name for name in sorted(EXPOSED) if sealed_refusal(policy, name, {})] == []
    refused = {name for name in WITHHELD_READS if sealed_refusal(policy, name, {})}
    # The withheld reads this name rule would let through: only the registry keeps them out.
    assert refused == WITHHELD_READS - {
        "tessera_data_cut_export",
        "tessera_data_availability_check",
    }


class NoTransport:
    """The profile check refuses a bad tool before it asks the control plane anything."""

    def request(self, *args, **kwargs):
        raise AssertionError("the control plane was asked")


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("tessera_approve_campaign", "owner_only"),
        ("tessera_experiment_judge", "tool_not_allowed"),
        ("tessera_submit_campaign_wave", "tool_not_allowed"),
        ("tessera_experiment_delegated_decision", "tool_not_allowed"),
        ("tessera_data_cut_export", "tool_not_allowed"),
        ("tessera_no_such_tool", "tool_not_allowed"),
    ],
)
def test_the_profile_check_refuses_a_forbidden_tool(host_registry, name, code):
    with pytest.raises(ToolsetRefused, match=f"^{code}$"):
        check_toolset(NoTransport(), host_registry, ["tessera_status", name])


# -- the calls ---------------------------------------------------------------------------------

# Beyond the tools' own scopes: a campaign to read, and authority to ask for. The control plane
# refuses a request for authority that the asking credential could not use.
SCOPES = sorted(
    {MCP_TOOLS[name].scope for name in EXPOSED} | {"campaign:submit", "authority:consume"}
)
LICENCE_POLICY = {
    "licence_label": "vendor-x",
    "allowed_providers": ["backblaze-b2"],
    "allowed_regions": ["us-west-004"],
    "max_cloud_copies": 1,
    "on_cancel": "delete",
    "max_lock_days": 365,
}
SESSION = {"client": "test", "model": "scripted", "session_id": "s1"}
WRAPPED = {"tessera_propose_research", "tessera_record_observation", "tessera_request_review"}
# These two need a module with a locked walk-forward plan: they have a test of their own.
FOLD_TOOLS = {"tessera_data_plan_fold_cuts", "tessera_data_fold_cuts"}


class Agent:
    """An enrolled agent with the scopes of ``EXPOSED`` and one record of each kind to read."""

    def __init__(self, world):
        self.world = world
        self.token = world.enroll(*SCOPES)
        self.transport = HttpControlTransport(world.served.origin, self.token, DESTINATION)
        self.registry = platform_registry(world.app)
        self.credential = self.get("/external-agent/status")["credential_id"]
        program = post(world.client, world.person, "/attempt-programs", {"name": "ledger"})["id"]
        plan = self.send("/experiments", {"content": experiment_content()})
        ledger = f"/attempt-programs/{program}"
        entry = {"kind": "diagnostic", "reason": "a first look"}
        entry = post(world.client, world.person, f"{ledger}/attempts", entry)
        enrollment = {"experiment_id": plan["id"]}
        enrollment = post(world.client, world.person, f"{ledger}/enrollment-proposals", enrollment)
        # A second plan, locked by the owner, so that a new version of it can be proposed.
        locked = self.send("/experiments", {"content": experiment_content(title="Second plan")})
        version = locked["version"]
        body = {"expected_content_digest": version["content_digest"]}
        path = f"/experiments/versions/{version['id']}/lock"
        post(world.client, world.person, path, body, expected=200)
        campaign = self.send(f"{world.base}/campaigns", {"spec": world.spec()})["id"]
        research = {"kind": "project", "name": "next", "purpose": "a follow-up"}
        research = {"proposal": research, "provenance": SESSION}
        recorded = self.send(f"{world.base}/agent-workflow-proposals", research)

        attempt = self._bound_attempt()
        cut = self._executed_cut()
        policy = post(world.client, world.owner, "/data/licence-policies", LICENCE_POLICY)

        program_id, content = {"program_id": program}, experiment_content(title="Third plan")
        connector = {"connector_id": "local.files"}
        self.arguments = {
            "tessera_experiment_status": {"experiment_id": plan["id"]},
            "tessera_experiment_validate": {"content": content},
            "tessera_experiment_propose": {"content": content},
            "tessera_experiment_propose_version": {
                "experiment_id": locked["id"],
                "content": experiment_content(title="Second plan, revised"),
                "reason": "a clearer title",
            },
            "tessera_attempt_program_status": program_id,
            "tessera_attempt_budget": program_id,
            "tessera_attempts_list": program_id,
            "tessera_attempt_status": {**program_id, "entry_id": entry["id"]},
            "tessera_attempt_enrollment_proposals_list": program_id,
            "tessera_attempt_enrollment_proposal_get": {
                **program_id,
                "proposal_id": enrollment["id"],
            },
            "tessera_attempt_split_binding": {"attempt_id": attempt["id"]},
            "tessera_campaign_retries": {"campaign_id": campaign},
            "tessera_read_generated_output": self._disclosed_output(),
            "tessera_data_request": {"request_id": cut},
            "tessera_data_journal": connector,
            "tessera_data_verify_log": connector,
            "tessera_data_cut_availability": {"request_id": cut},
            "tessera_data_snapshot_availability": {"snapshot_id": world.seed.snapshot_id},
            "tessera_data_plan_fold_cuts": {
                **connector,
                "module_id": "missing.module",
                "split_lock_ids": ["missing"],
                "sessions": ["2026-01-05"],
                "sessions_pin": "sessions",
                "roles": ["train"],
            },
            "tessera_data_fold_cuts": {"plan_digest": "a" * 64},
            "tessera_data_licence_policy": {"policy_id": policy["policy_id"]},
            "tessera_propose_research": research,
            "tessera_record_observation": {
                "attempt_id": attempt["id"],
                "expected_attempt_revision": attempt["revision"],
                "summary": "nothing unusual",
                "artifact_ids": [],
                "provenance": SESSION,
            },
            "tessera_request_review": {
                "subject_type": "proposal",
                "subject_id": recorded["id"],
                "expected_revision": 1,
                "reason": "please check the purpose",
            },
            "tessera_request_authority": {
                "bounds": {**world.grant.bounds, "subject_credential_id": self.credential}
            },
        }

    def _bound_attempt(self):
        """An attempt this agent admitted under a grant of its own, bound to a split lock."""
        world = self.world
        bounds = {
            **world.grant.bounds,
            "subject_credential_id": self.credential,
            "actions": ["attempt:admit"],
            "delegation_depth": 0,
        }
        grants = f"{world.base}/agent-authority-grants"
        grant = post(world.client, world.person, grants, {"bounds": bounds})
        path = f"/agent-authority-grants/{grant['id']}/consume"
        attempt = self.send(path, admit_payload(bounds))["result"]
        partitions = {"train": {"keys": ["a"]}, "test": {"keys": ["b"]}}
        body = {"name": "split", "partitions": partitions}
        lock = post(world.client, world.person, f"{world.base}/split-locks", body)
        body = {"expected_revision": 1, "split_lock_id": lock["id"], "seed": 0}
        body["metrics"] = [{"name": "rmse", "partition": "test", "unit": "kcal/mol"}]
        path = f"/experiment-attempts/{attempt['id']}/split-binding"
        post(world.client, world.person, path, body)
        sql = "SELECT id, revision FROM research_experiment_admitted_attempts WHERE id=?"
        return dict(world.rows(sql, attempt["id"])[0])

    def _executed_cut(self):
        """The owner's ingest of one synthetic file and an executed cut of it; the cut's id."""
        world = self.world
        files = world.tmp / "files"
        files.mkdir()
        row = "entity,field,event_time,value\ns1,close,2026-01-02T21:00:00Z,10.5\n"
        (files / "day.csv").write_text(row)
        connectors = {"local.files": {"settings": {"root": str(files)}}}
        config = {"data_root": str(world.tmp / "data"), "connectors": connectors}
        private(world.grant.state / "research-data.json", json.dumps(config))
        owner = {**world.owner, "X-Tessera-Automation": DESKTOP_OWNER_LABEL}
        ingest = {
            "connector_id": "local.files",
            "request": {"paths": ["day.csv"]},
            "window": {"start": "2026-01-02", "end": "2026-01-02"},
        }
        cut = {"connector_id": "local.files", "kind": "log_export"}
        for path, body, action in (
            ("/data/ingests", ingest, "run"),
            ("/data/cuts", cut, "execute"),
        ):
            row = post(world.client, owner, path, body)
            digest = {"expected_request_digest": row["request_digest"]}
            done = post(world.client, owner, f"{path}/{row['id']}/{action}", digest, expected=200)
            assert done["status"] == "succeeded", done
        return done["id"]

    def _disclosed_output(self):
        """Another agent's public output, disclosed to this one by a person."""
        world = self.world
        token = world.enroll("context:read", "provenance:append")
        author = {"Authorization": "Bearer " + token, "X-Agent-Destination": DESTINATION}
        status = world.client.get("/external-agent/status", headers=author).json()
        to_author = {"credential_id": status["credential_id"], "destination": DESTINATION}
        context = {
            **to_author,
            "title": "public",
            "body": "public source context",
            "classification": "public",
            "disclosure_approved": True,
        }
        context = post(world.client, world.owner, f"{world.base}/agent-contexts", context)
        pins = {
            "model_id": "scripted",
            "run_id": "run-one",
            "session_id": "session-one",
            "harness_instance_id": "harness-one",
            "context_id": context["id"],
            "context_digest": "a" * 64,
            "skill_digest": "b" * 64,
            "config_digest": "c" * 64,
            "task_id": None,
            "operation_id": None,
        }
        expires = (datetime.now(UTC) + timedelta(minutes=30)).isoformat()
        grant = {
            **to_author,
            "action": "generated-output:register",
            "output_kind": "critic_review",
            "pins": pins,
            "public_output_admitted": True,
            "max_outputs": 1,
            "max_total_bytes": 1024,
            "expires_at": expires,
        }
        grant = post(world.client, world.owner, f"{world.base}/generated-output-grants", grant)
        content = b"A public remark; a person must review it."
        output = {
            "grant_id": grant["id"],
            "expected_revision": 1,
            "pins": pins,
            "source_event_id": "message-one",
            "source_sequence": 1,
            "output_kind": "critic_review",
            "visibility": "public",
            "sha256": hashlib.sha256(content).hexdigest(),
            "content_base64": base64.b64encode(content).decode(),
        }
        output = post(world.client, author, f"{world.base}/generated-outputs", output)
        disclosure = {
            "credential_id": self.credential,
            "destination": DESTINATION,
            "disclosure_approved": True,
            "expires_at": expires,
        }
        path = f"/generated-outputs/{output['id']}/disclosures"
        disclosure = post(world.client, world.owner, path, disclosure)
        return {"output_id": output["id"], "disclosure_id": disclosure["id"]}

    def get(self, path):
        status, _, answer = self.transport.request("GET", path, None, None)
        assert status == 200, answer
        return answer

    def send(self, path, body):
        status, _, answer = self.transport.request("POST", path, body, os.urandom(8).hex())
        assert status in (200, 201), answer
        return answer

    def call(self, name, arguments, *, project=None):
        """One call as the hosted loop makes it."""
        spec = self.registry.spec(name)
        assert route_of(spec) == "direct", name
        router = ToolRouter(ControlToolExecutor(self.transport, project or self.world.project))
        key = os.urandom(8).hex() if spec.entry.mutates else None
        return router.direct(spec, arguments, idempotency_key=key, run_id="run-access")


@pytest.fixture
def agent(world):
    return Agent(world)


def _valid_answer(registry, name, output):
    jsonschema = pytest.importorskip("jsonschema")
    schema = {
        **registry.spec(name).entry.output_schema,
        "$defs": registry.export_manifest()["$defs"],
    }
    jsonschema.Draft202012Validator(schema).validate(output)


def test_a_profile_naming_the_exposed_tools_is_admitted(agent, host_registry):
    """The host's copy of the manifest, checked against the live control plane."""
    check_toolset(agent.transport, host_registry, EXPOSED)
    for name in sorted(EXPOSED):
        check_toolset(agent.transport, host_registry, [name])


def test_the_loop_calls_every_exposed_tool_as_an_enrolled_agent(agent):
    jsonschema = pytest.importorskip("jsonschema")
    refused = {}
    for name in sorted(EXPOSED):
        entry = agent.registry.spec(name).entry
        arguments = agent.arguments.get(name, {})
        if name == "tessera_experiments_list":
            arguments = {"type": "plan"}  # the one argument its schema makes an agent give
        jsonschema.Draft202012Validator(entry.input_schema).validate(arguments)
        outcome = agent.call(name, arguments)
        if outcome.refusal is not None:
            refused[name] = (outcome.http_status, outcome.refusal.code)
            continue
        _valid_answer(agent.registry, name, outcome.output)
    # Never a 403: the agent may use both, and there is no such plan.
    assert refused.keys() == FOLD_TOOLS, refused
    assert {status for status, _ in refused.values()} <= {404, 409}, refused


def test_a_request_for_authority_is_recorded_and_grants_nothing(agent):
    world, name = agent.world, "tessera_request_authority"
    tables = ("agent_authority_grants", "agent_authority_requests")

    def counts():
        return [world.rows(f"SELECT count(*) AS n FROM {table}")[0]["n"] for table in tables]

    grants, requests = counts()
    outcome = agent.call(name, agent.arguments[name])
    assert outcome.refusal is None and outcome.output["authority_effect"] == "none"
    assert counts() == [grants, requests + 1]
    # Not for another credential, and not by one that could not use what it asks for.
    other = {"bounds": world.grant.bounds}
    assert agent.call(name, other).http_status == 403
    token = world.enroll("authority:request", "context:read")
    narrow = HttpControlTransport(world.served.origin, token, DESTINATION)
    _, _, status = narrow.request("GET", "/external-agent/status", None, None)
    own = {"bounds": {**world.grant.bounds, "subject_credential_id": status["credential_id"]}}
    executor = ControlToolExecutor(narrow, world.project)
    spec = agent.registry.spec(name)
    outcome = executor.direct(spec, own, idempotency_key="k-narrow", run_id="run-access")
    assert outcome.http_status == 403
    assert counts() == [grants, requests + 1]


def test_fold_cuts_are_planned_and_read_from_a_locked_plan(agent, monkeypatch):
    world = agent.world
    folds.Plan(monkeypatch)
    owner = {**world.owner, "X-Tessera-Automation": DESKTOP_OWNER_LABEL}
    data = SimpleNamespace(client=world.client, owner=owner)
    body = folds.body([folds.make_lock(data, folds.WINTER, project_id=world.project)])
    planned = agent.call("tessera_data_plan_fold_cuts", body)
    assert planned.refusal is None, planned
    _valid_answer(agent.registry, "tessera_data_plan_fold_cuts", planned.output)
    digest = {"plan_digest": planned.output["plan_digest"]}
    assert agent.call("tessera_data_fold_cuts", digest).http_status == 404  # the plan stored none
    proposed = folds.propose(data, body, headers=owner)
    assert proposed.status_code == 201, proposed.text
    read = agent.call("tessera_data_fold_cuts", digest)
    assert read.refusal is None, read
    _valid_answer(agent.registry, "tessera_data_fold_cuts", read.output)


def test_the_mcp_server_calls_every_exposed_tool_as_an_enrolled_agent(agent):
    """The client adds defaults of its own (a project, a scan); none turns into a refusal."""
    refused = {}
    with agent.world.bridge(EXPOSED, token=agent.token) as bridge:
        assert {tool["name"] for tool in bridge.tools()} == EXPOSED
        for name in sorted(EXPOSED):
            arguments = agent.arguments.get(name, {})
            if name in WRAPPED:
                arguments = {"payload": arguments}
            if agent.registry.spec(name).entry.mutates:
                arguments = {**arguments, "idempotency_key": os.urandom(8).hex()}
            text, is_error = bridge.call(name, arguments)
            if is_error:
                refused[name] = text
        assert refused.keys() == FOLD_TOOLS, refused
        assert not [text for text in refused.values() if "HTTP 403" in text], refused

        # The default list holds plans; asking for runs, everything or a project is refused.
        text, is_error = bridge.call("tessera_experiments_list", {})
        assert not is_error and {e["type"] for e in json.loads(text)["experiments"]} == {"plan"}
        for wider in (
            {"type": "all"},
            {"type": "run"},
            {"project_id": agent.world.project},
            {"project_id": "another-project"},
        ):
            text, is_error = bridge.call("tessera_experiments_list", wider)
            assert is_error and "HTTP 403" in text, (wider, text)


def test_another_project_or_a_wider_scope_is_refused(agent):
    world = agent.world
    other = post(world.client, world.owner, "/projects", {"name": "other"})["id"]
    in_project = [n for n in sorted(EXPOSED) if "{project_id}" in MCP_TOOLS[n].path]
    assert len(in_project) == 8
    for name in in_project:
        outcome = agent.call(name, agent.arguments.get(name, {}), project=other)
        assert outcome.refusal is not None and outcome.http_status in (403, 404), name
        # The model cannot name another project either: the executor's own always wins in a path.
        if name == "tessera_unattended_authority":
            assert agent.call(name, {"project_id": other}).output["project_id"] == world.project
    for project in (world.project, other):
        wider = {"type": "run", "project_id": project}
        assert agent.call("tessera_experiments_list", wider).http_status == 403
        wider = {"type": "all", "project_id": project}
        assert agent.call("tessera_experiments_list", wider).http_status == 403
    # ``all`` without a project holds no run, so it shows an agent no more than its two types.
    listed = agent.call("tessera_experiments_list", {"type": "all"}).output
    assert listed["project_id"] is None and {e["type"] for e in listed["experiments"]} == {"plan"}
    # An agent without a tool's scope is refused by the control plane, whatever its toolset says.
    narrow = HttpControlTransport(world.served.origin, world.enroll("context:read"), DESTINATION)
    executor = ControlToolExecutor(narrow, world.project)
    for name in ("tessera_data_connectors", "tessera_attempt_programs_list"):
        spec = agent.registry.spec(name)
        outcome = executor.direct(spec, {}, idempotency_key=None, run_id="run-access")
        assert outcome.http_status == 403, name


def _status_and_answer(agent, path):
    status, _, answer = agent.transport.request("GET", path, None, None)
    return status, answer


def test_a_path_argument_cannot_name_another_route(agent):
    """The server unquotes the path before it routes, so an encoded slash would be a separator:
    the executor refuses it and sends nothing."""
    program = agent.arguments["tessera_attempt_program_status"]["program_id"]
    plan = agent.arguments["tessera_experiment_status"]["experiment_id"]
    view = agent.call("tessera_experiment_status", {"experiment_id": plan}).output
    version = (view.get("version") or view["versions"][0])["id"]
    # The control: sent encoded, the first reaches the scores this agent is given no tool for.
    status, answer = _status_and_answer(agent, f"/attempt-programs/{program}%2Fscores")
    assert status == 200 and "scores" in answer, answer

    sent = []
    real = agent.transport

    class Recording:
        def request(self, method, path, *args, **kwargs):
            sent.append(path)
            return real.request(method, path, *args, **kwargs)

    agent.transport = Recording()
    status_tool, experiment = "tessera_attempt_program_status", "tessera_experiment_status"
    cases = [
        (status_tool, {"program_id": f"{program}/scores"}),
        (experiment, {"experiment_id": f"versions/{version}/lock-preview"}),
        ("tessera_get_campaign_receipt", {"campaign_id": "a/../b"}),
        ("tessera_cancel_campaign", {"campaign_id": "a/stages/b", "reason": "r"}),
    ]
    for bad in (
        "a\\b",
        "a\nb",
        "a\x00",
        "a\x7f",
        "",
        ".",
        "..",
        "a" * 257,
        "\ud800",
        7,
        True,
        ["a"],
        {"a": "b"},
        None,
    ):
        cases.append((experiment, {"experiment_id": bad}))
    for name, arguments in cases:
        outcome = agent.call(name, arguments)
        assert outcome.refusal is not None, arguments
        assert outcome.refusal.code == "invalid_request", arguments
        assert outcome.output is None and outcome.http_status is None, arguments
    assert sent == []
    # An ordinary identifier still travels, encoded.
    assert agent.call(experiment, {"experiment_id": plan}).refusal is None
    assert agent.call(experiment, {"experiment_id": "a b?c#d"}).http_status in (403, 404)
    assert sent == [f"/experiments/{plan}", "/experiments/a%20b%3Fc%23d"]


def test_preview_commit_and_read_paths_hold_no_argument(agent):
    """Their arguments travel in the body: only the tool's own name and the project are in a
    path."""
    sent = []

    class Transport:
        def request(self, method, path, body, key, headers=None):
            sent.append(path)
            return 409, {}, {"detail": "no"}

    executor = ControlToolExecutor(Transport(), "p")
    spec = agent.registry.spec("tessera_get_campaign")
    arguments, run = {"campaign_id": "../x/y"}, {"run_id": "r"}
    executor.read(spec, arguments, as_of_cursor=None, **run)
    executor.preview(spec, arguments, as_of_cursor=None, **run)
    executor.commit(spec, arguments, preview_digest="d", idempotency_key="k", **run)
    base = "/projects/p/agent-tools/tessera_get_campaign/"
    assert sent == [base + phase for phase in ("read", "preview", "commit")]
