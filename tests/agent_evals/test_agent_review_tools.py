"""Research/review-job tools and ``tessera_campaign_logs`` for hosted agents (ADR 0084, 0201,
0281): loop-callable with mounted handlers, scoped and project-bound by the control plane, and
a review job's budget held against the agent's daily model cap at the host. In-process control
plane, synthetic data, no network, no model provider."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from agent_eval_world import EvalWorld

from tessera_agent.agent_eval import Scenario
from tessera_agent.agent_loop import ControlToolExecutor, route_of
from tessera_agent.agent_policy import (
    AGENT_CAP_MODEL_DAY,
    AgentBudget,
    AgentPolicy,
    PolicyToolExecutor,
)
from tessera_agent.agent_supervisor import check_toolset, registry_from_manifest
from tessera_agent.remote_reasoning_store import ReasoningStore
from tessera_control.store import canonical_digest
from tessera_control.tool_registry import RunToolset
from tessera_control.tool_registry_platform import LOOP_CALLABLE_TOOLS

ROOT = Path(__file__).resolve().parents[2]
AGENT = "chem-researcher"
REVIEW_READS = {
    "tessera_list_review_jobs",
    "tessera_read_review_job",
    "tessera_list_review_findings",
    "tessera_read_review_finding",
}
SUBMIT = "tessera_submit_review_job"
LOGS = "tessera_campaign_logs"
ADDED = REVIEW_READS | {SUBMIT, LOGS}
ALL_SCOPES = ["review:submit", "review:read", "campaign:logs"]
PROMPT = "b" * 64


def _world(tmp_path: Path, scopes=ALL_SCOPES, **seed) -> EvalWorld:
    scenario = Scenario.from_dict(
        {
            "version": 1,
            "name": "agent_review_tools",
            "kind": "ordinary",
            "description": "review tools",
            "seed": {"review_destination": "dest-eval", "run_scopes_extra": list(scopes), **seed},
            "run": {"goal": "g", "allowlist": ["stop"], "limits": {}},
            "script": [{"text": "x"}],
            "expect": {"state": "completed", "code": None, "refusals": []},
        }
    )
    world = EvalWorld(scenario, tmp_path / "world")
    world.registry()  # the app serves the registry the loop resolves against
    return world


@pytest.fixture
def world(tmp_path):
    found = _world(tmp_path)
    yield found
    found.close()


def _job(world: EvalWorld, **over) -> dict:
    return {
        "kind": "plan_review",
        "title": "Review the toy scoring plan",
        "inputs": [{"snapshot_id": world.env.snapshot_id, "digest": world.env.snapshot_digest}],
        "prompt_digest": PROMPT,
        "destination_id": "dest-eval",
        "tier": "sonnet",
        "budget_cents": 20,
        **over,
    }


def _remote(world: EvalWorld, project_id: str | None = None) -> ControlToolExecutor:
    return ControlToolExecutor(world.run_transport(), project_id or world.project_id)


def _call(executor, world: EvalWorld, name: str, arguments: dict, key: str | None = None):
    spec = world.registry().spec(name)
    mutating = spec.entry.mutates
    return executor.direct(
        spec,
        arguments,
        idempotency_key=(key or f"k-{name}-{canonical_digest(arguments)[:16]}")
        if mutating
        else None,
        run_id="run-review",
    )


def _outside(outcome) -> bool:
    """Refused as another project's (403) or as absent (404, ``not_found`` unless the
    control plane sent another code with a "... not found" detail)."""
    refusal = outcome.refusal
    return refusal is not None and (
        refusal.code in {"forbidden", "not_found"} or "not found" in refusal.detail.lower()
    )


def _review_jobs(world: EvalWorld) -> list:
    return world.env.query("SELECT id, project_id, actor_id, state FROM review_jobs")


# -- registry, manifest and template ---------------------------------------------------------


def test_review_and_log_tools_are_loop_callable_with_mounted_handlers(world):
    assert ADDED <= LOOP_CALLABLE_TOOLS
    registry = world.registry()
    scopes = {SUBMIT: "review:submit", LOGS: "campaign:logs"}
    for name in ADDED:
        entry = registry.spec(name).entry
        assert entry.loop_callable and entry.available, name
        assert entry.mcp_scope == scopes.get(name, "review:read"), name
        # An ordinary route call (not a cursor read, not preview/commit): the control plane's
        # route checks the scope and the project on every call.
        assert route_of(registry.spec(name)) == "direct", name
    submit = registry.spec(SUBMIT).entry
    assert (submit.permission, submit.mutates, submit.idempotency_key_required) == (
        "propose",
        True,
        True,
    )
    assert AGENT_CAP_MODEL_DAY in submit.refusal_codes
    for name in REVIEW_READS | {LOGS}:
        entry = registry.spec(name).entry
        assert entry.permission == "read" and not entry.mutates, name
    # A person's decisions stay out of every run; the git-remote code review is not added here.
    for name in (
        "tessera_approve_review_job_tier",
        "tessera_resolve_review_finding",
        "tessera_submit_code_review",
    ):
        assert name not in LOOP_CALLABLE_TOOLS
        assert not registry.spec(name).entry.loop_callable, name
    RunToolset.build(registry, sorted(ADDED))
    # The host's copy of the agent view builds the same toolset digest as the control plane.
    document = json.loads((ROOT / "docs/agent-tools/platform-agent-manifest.json").read_text())
    check_toolset(world.run_transport(), registry_from_manifest(document), sorted(ADDED))


def test_chem_researcher_template_allows_the_review_and_log_tools():
    template = json.loads(
        (ROOT / "deploy/remote-agent-platform/agents/chem-researcher.json").read_text()
    )
    tools = set(template["tools"])
    assert ADDED <= tools
    assert not any("approve" in name or "resolve" in name for name in tools)
    assert "tessera_submit_code_review" not in tools
    assert template["tools"] == sorted(template["tools"])


# -- the agent-tools endpoints never serve them another way ----------------------------------


def test_agent_tools_endpoints_refuse_the_direct_review_and_log_tools(world):
    transport = world.run_transport()
    base = f"/projects/{world.project_id}/agent-tools"
    for name in (*sorted(REVIEW_READS), LOGS):
        status, _, body = transport.request(
            "POST", f"{base}/{name}/read", {"arguments": {}, "as_of_cursor": None}, None
        )
        assert status >= 400 and body["code"] == "invalid_request", (name, body)
    bodies = {
        "preview": {"arguments": _job(world), "run_id": "run-review"},
        "commit": {"arguments": _job(world), "preview_digest": "x" * 64, "run_id": "run-review"},
    }
    for phase, request in bodies.items():
        status, _, body = transport.request(
            "POST", f"{base}/{SUBMIT}/{phase}", request, "k-phase-" + phase
        )
        assert status >= 400 and body["code"] == "invalid_request", (phase, body)
    assert _review_jobs(world) == []


# -- scopes and project binding at the control plane -----------------------------------------


def test_each_tool_needs_its_own_scope(tmp_path):
    world = _world(tmp_path, scopes=[])
    try:
        remote = _remote(world)
        campaign = world.env.submit(world.run_actor, world.spec({"budget_cap_cents": 10}))
        calls = [
            (SUBMIT, _job(world)),
            ("tessera_list_review_jobs", {}),
            ("tessera_read_review_job", {"job_id": "review_job_" + "0" * 32}),
            ("tessera_list_review_findings", {}),
            ("tessera_read_review_finding", {"finding_id": "review_finding_" + "0" * 32}),
            (LOGS, {"campaign_id": campaign["id"]}),
        ]
        for name, arguments in calls:
            outcome = _call(remote, world, name, arguments)
            assert outcome.refusal is not None and outcome.refusal.code == "forbidden", name
        assert _review_jobs(world) == []
    finally:
        world.close()

    # review:read alone reads but never submits.
    reader = _world(tmp_path / "reader", scopes=["review:read"])
    try:
        remote = _remote(reader)
        refused = _call(remote, reader, SUBMIT, _job(reader))
        assert refused.refusal is not None and refused.refusal.code == "forbidden"
        listed = _call(remote, reader, "tessera_list_review_jobs", {})
        assert listed.refusal is None and listed.output == {"jobs": []}
    finally:
        reader.close()


def test_review_jobs_and_logs_stay_inside_the_credentials_project(world):
    remote = _remote(world)
    submitted = _call(remote, world, SUBMIT, _job(world))
    assert submitted.refusal is None, submitted.refusal
    job = submitted.output
    assert job["project_id"] == world.project_id and job["state"] == "queued"
    assert job["advisory"] is True and job["execution_authorized"] is False
    # The job record carries its receipt digest (none until a runner records findings).
    read = _call(remote, world, "tessera_read_review_job", {"job_id": job["id"]})
    assert read.refusal is None and read.output["id"] == job["id"]
    assert read.output["receipt_digest"] is None
    assert read.output["submitter_principal_id"] == world.run_actor["id"]
    listed = _call(remote, world, "tessera_list_review_jobs", {"kind": "plan_review"})
    assert [item["id"] for item in listed.output["jobs"]] == [job["id"]]
    found = _call(remote, world, "tessera_list_review_findings", {"job_id": job["id"]})
    assert found.refusal is None and found.output == {"findings": []}

    # Another project of the same organization: the run's credential is bound to its own.
    _, other = world.env.plain.create_project(
        world.env.owner, "other-project", canonical_digest({"name": "Other"}), {"name": "Other"}
    )
    elsewhere = _remote(world, other["id"])
    for name, arguments in ((SUBMIT, _job(world)), ("tessera_list_review_jobs", {})):
        outcome = _call(elsewhere, world, name, arguments)
        assert _outside(outcome), (name, outcome.refusal)
    world.env.execute("UPDATE review_jobs SET project_id=? WHERE id=?", other["id"], job["id"])
    moved = _call(remote, world, "tessera_read_review_job", {"job_id": job["id"]})
    assert _outside(moved), moved.refusal
    world.env.execute("UPDATE review_jobs SET project_id=? WHERE id=?", world.project_id, job["id"])

    # Campaign logs: the agent's own campaign only (audit O-05); another principal's campaign
    # in the same project reads as not found.
    mine = world.env.submit(world.run_actor, world.spec({"budget_cap_cents": 10}))
    logs = _call(remote, world, LOGS, {"campaign_id": mine["id"]})
    assert logs.refusal is None, logs.refusal
    assert logs.output["campaign_id"] == mine["id"] and "stages" in logs.output
    theirs = world.env.submit(None, world.spec({"budget_cap_cents": 10}))
    hidden = _call(remote, world, LOGS, {"campaign_id": theirs["id"]})
    assert _outside(hidden), hidden.refusal


# -- the agent host's policy: a review job's budget is held against the model cap ------------


class Host:
    def __init__(self, world: EvalWorld, tmp_path: Path, **policy):
        self.world = world
        self.store = ReasoningStore(tmp_path / "loop-state")
        self.now = 1_800_000_000.0
        self.policy = AgentPolicy(agent=AGENT, project_id=world.project_id, **policy)
        self.budget = AgentBudget(self.policy, self.store, clock=self.clock)
        self.executor = PolicyToolExecutor(_remote(world), self.budget)

    def clock(self) -> float:
        self.now += 0.001
        return self.now

    def call(self, name: str, arguments: dict, key: str | None = None):
        return _call(self.executor, self.world, name, arguments, key)

    def close(self) -> None:
        self.store.close()


@pytest.fixture
def host(world, tmp_path):
    found = Host(world, tmp_path, model_cents_per_day=50, sealed_scopes=("sealed-labels",))
    yield found
    found.close()


def test_review_job_budget_is_held_against_the_agents_daily_model_cap(host, world):
    first = host.call(SUBMIT, _job(world, budget_cents=30), key="review-1")
    assert first.refusal is None, first.refusal
    assert host.budget.model_spent_today() == 30
    assert host.budget.view()["model_cents_remaining_today"] == 20
    # A re-sent submit under the same key replays at the server and is not held twice.
    again = host.call(SUBMIT, _job(world, budget_cents=30), key="review-1")
    assert again.refusal is None and again.output["id"] == first.output["id"]
    assert host.budget.model_spent_today() == 30
    # A second job past what is left today is refused before the control plane is asked.
    over = host.call(SUBMIT, _job(world, budget_cents=25, title="second"), key="review-2")
    assert over.refusal is not None and over.refusal.code == AGENT_CAP_MODEL_DAY
    assert len(_review_jobs(world)) == 1
    assert host.budget.model_spent_today() == 30
    # Within what is left it goes through.
    fits = host.call(SUBMIT, _job(world, budget_cents=20, title="third"), key="review-3")
    assert fits.refusal is None, fits.refusal
    assert host.budget.model_spent_today() == 50
    assert len(_review_jobs(world)) == 2


def test_a_definite_4xx_releases_the_hold_and_a_policy_conflict_keeps_it(host, world):
    # An unconfigured tier is a 422: the store refused before any write, so no job exists.
    unknown = host.call(SUBMIT, _job(world, tier="no-such-tier"), key="review-x")
    assert unknown.refusal is not None and unknown.http_status == 422
    assert host.budget.model_spent_today() == 0
    assert _review_jobs(world) == []
    # The same key later, with the tier fixed, is held again (a new hold sequence).
    fixed = host.call(SUBMIT, _job(world, budget_cents=10), key="review-x")
    assert fixed.refusal is None, fixed.refusal
    assert host.budget.model_spent_today() == 10
    # A policy refusal is a 409, which an idempotent replay can also answer while the job
    # exists: the host cannot tell them apart, so the hold stays (fail closed, ADR 0340).
    refused = host.call(SUBMIT, _job(world, destination_id="not-enrolled"), key="review-y")
    assert refused.refusal is not None and refused.http_status == 409
    assert "destination_not_enrolled" in refused.refusal.detail
    assert len(_review_jobs(world)) == 1
    assert host.budget.model_spent_today() == 30


class _Answer:
    """A control-plane transport that answers every call with one status (or raises)."""

    def __init__(self, status: int | None, body=None):
        self.status, self.body, self.calls = status, body, 0

    def request(self, method, path, body, key, headers=None):
        self.calls += 1
        if self.status is None:
            raise ConnectionError("reset by peer")
        return self.status, {}, self.body if self.body is not None else {"detail": "x"}


def _held(world: EvalWorld, tmp_path: Path, transport, *, key="review-h", host=None):
    host = host or Host(world, tmp_path, model_cents_per_day=100)
    gate = PolicyToolExecutor(ControlToolExecutor(transport, world.project_id), host.budget)
    outcome = _call(gate, world, SUBMIT, _job(world, budget_cents=40), key=key)
    return host, outcome


def _hold_rows(host: Host) -> list[tuple[int, str]]:
    rows = host.store.db.execute(
        "SELECT seq, op FROM agent_model_spend WHERE run_id LIKE 'review-job:%' ORDER BY seq, op"
    ).fetchall()
    return [(int(row["seq"]), row["op"]) for row in rows]


@pytest.mark.parametrize("status", [500, 502, 503, 504, 408, 409, 429])
def test_an_uncertain_answer_keeps_the_review_hold(world, tmp_path, status):
    host, outcome = _held(world, tmp_path, _Answer(status))
    try:
        assert outcome.refusal is not None and outcome.http_status == status
        assert host.budget.model_spent_today() == 40
        assert _hold_rows(host) == [(0, "reserved")]
    finally:
        host.close()


def test_a_transport_failure_keeps_the_review_hold(world, tmp_path):
    host, outcome = _held(world, tmp_path, _Answer(None))
    try:
        assert outcome.refusal is not None and outcome.refusal.code == "tool_transport_failed"
        assert outcome.http_status is None
        assert host.budget.model_spent_today() == 40
    finally:
        host.close()


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_a_definite_4xx_releases_the_review_hold(world, tmp_path, status):
    host, outcome = _held(world, tmp_path, _Answer(status))
    try:
        assert outcome.refusal is not None and outcome.http_status == status
        assert host.budget.model_spent_today() == 0
        assert _hold_rows(host) == [(0, "released"), (0, "reserved")]
    finally:
        host.close()


def test_a_refusal_without_an_http_status_keeps_the_review_hold(world, tmp_path):
    from tessera_agent.agent_loop import ToolOutcome
    from tessera_control.tool_registry import Refusal

    class Inner:
        def direct(self, spec, arguments, **kw):
            return ToolOutcome(refusal=Refusal("invalid", "refused somewhere"))

    host = Host(world, tmp_path, model_cents_per_day=100)
    try:
        outcome = _call(PolicyToolExecutor(Inner(), host.budget), world, SUBMIT, _job(world))
        assert outcome.refusal is not None
        assert host.budget.model_spent_today() == 20
    finally:
        host.close()


def test_a_replay_after_an_uncertain_answer_takes_no_second_hold(world, tmp_path):
    host, first = _held(world, tmp_path, _Answer(502))
    try:
        assert first.refusal is not None
        # The loop re-sends under the same key; the job had landed and the server replays it.
        _, again = _held(world, tmp_path, _Answer(201, {"id": "review_job_x"}), host=host)
        assert again.refusal is None and again.output == {"id": "review_job_x"}
        assert host.budget.model_spent_today() == 40
        assert _hold_rows(host) == [(0, "reserved")]
        # A later 4xx without a code says nothing about the earlier send, so the live hold stays.
        _held(world, tmp_path, _Answer(400), host=host)
        assert _hold_rows(host) == [(0, "reserved")]
        assert host.budget.model_spent_today() == 40
        # A later coded refusal that the control plane gives after its key lookup releases it.
        _held(world, tmp_path, _Answer(404, {"code": "not_found", "detail": "x"}), host=host)
        assert _hold_rows(host) == [(0, "released"), (0, "reserved")]
        assert host.budget.model_spent_today() == 0
    finally:
        host.close()


def test_a_successful_review_submit_keeps_its_hold(world, tmp_path):
    host, outcome = _held(world, tmp_path, _Answer(201, {"id": "review_job_ok"}))
    try:
        assert outcome.refusal is None and outcome.http_status is None
        assert host.budget.model_spent_today() == 40
    finally:
        host.close()


def test_a_nested_body_is_refused_before_any_hold(world, tmp_path):
    transport = _Answer(201, {"id": "review_job_nested"})
    host = Host(world, tmp_path, model_cents_per_day=100)
    try:
        gate = PolicyToolExecutor(ControlToolExecutor(transport, world.project_id), host.budget)
        arguments = {**_job(world, budget_cents=50), "body": {"budget_cents": 0}}
        outcome = _call(gate, world, SUBMIT, arguments, key="review-nested")
        assert outcome.refusal is not None and outcome.refusal.code == AGENT_CAP_MODEL_DAY
        assert transport.calls == 0
        assert host.budget.model_spent_today() == 0
    finally:
        host.close()


def test_unreadable_budget_and_sealed_scope_are_refused_at_the_host(host, world):
    for arguments in (
        {k: v for k, v in _job(world).items() if k != "budget_cents"},
        _job(world, budget_cents="20"),
        _job(world, budget_cents=-1),
    ):
        outcome = host.call(SUBMIT, arguments, key="review-bad")
        assert outcome.refusal is not None and outcome.refusal.code == AGENT_CAP_MODEL_DAY
    sealed = host.call(SUBMIT, _job(world, title="sealed-labels"), key="review-sealed")
    assert sealed.refusal is not None and sealed.refusal.code == "sealed_partition"
    assert _review_jobs(world) == []
    assert host.budget.model_spent_today() == 0
    # Reads pass the host's sealed check and go to the control plane unchanged.
    listed = host.call("tessera_list_review_jobs", {})
    assert listed.refusal is None and listed.output == {"jobs": []}
