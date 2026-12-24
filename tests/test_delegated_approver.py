"""The delegated approver service (ADR 0353) against the real control-plane app and SQLite store.

T4: a hosted agent submits a wave; a separate approver process gets every in-cap campaign approved
through ``POST /campaigns/{id}/delegated-approval`` with no human-role request, and a campaign one
cent over is escalated ``outside_delegation`` and asked about once. T5: the submitting agent, an
approver on its credential, in its run tree, or without run headers is refused by the server.
Synthetic data only; nothing leaves the process.
"""

from __future__ import annotations

import json
import os
import re
import signal
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "agent_evals"))

from agent_eval_world import DECIDE_SCOPE, DEST, AppTransport  # noqa: E402
from test_agent_supervisor_scripted import _calls, _owner, _world, _write  # noqa: E402

from tessera_agent import delegated_approver as da  # noqa: E402
from tessera_agent.agent_policy import AgentPolicy, AutoApprove  # noqa: E402
from tessera_agent.agent_supervisor import (  # noqa: E402
    AgentSupervisor,
    build_hosted_agent,
    load_agent,
    scripted_provider,
)
from tessera_agent.remote_reasoning_store import ReasoningStore  # noqa: E402
from tessera_control.migrations import LATEST_SCHEMA_VERSION  # noqa: E402
from tessera_control.self_approval import RUN_HEADER, RUN_ID_PATTERN, RUN_ROOT_HEADER  # noqa: E402
from tessera_control.store import canonical_digest  # noqa: E402

AGENT = "chem-researcher"
NAME = "delegated-approver"
UID = os.getuid()
SCOPES = [DECIDE_SCOPE, "loop:pause"]
MAX_LIVE_CAMPAIGNS = 6


@pytest.fixture
def world(tmp_path):
    found = _world(tmp_path)
    try:
        # The fixture project admits one campaign at a time. An agent's live campaigns are bound by
        # the lower of its policy and this person-set limit, so a wave needs both raised.
        found.env.execute(
            "UPDATE execution_project_limits SET max_concurrency=?", MAX_LIVE_CAMPAIGNS
        )
        yield found
    finally:
        found.close()


def _delegation(world, ceiling=100, per_run=20, key="deleg-1", **terms) -> str:
    body = {
        "terms": {
            "budget_ceiling_cents": ceiling,
            "per_run_cap_cents": per_run,
            "allowed_providers": ["local-docker"],
            **terms,
        },
        "expires_at": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
    }
    status, found = _owner(world, "POST", "/approval-delegations", body, key)
    assert status == 201, found
    return found["id"]


def _headers(world, name, scopes):
    actor = world.env.agent(list(scopes), name=name)
    return actor, {
        "Authorization": f"Bearer synthetic-{name}-token-" + "x" * 30,
        "X-Agent-Destination": DEST,
    }


def _pre_rule_headers(world, name, scopes):
    """Like ``_headers``, for a credential that proposes, decides and hosts. Enrolment refuses one
    (seat rule S4); these tests check the layers behind that refusal, so the decide scope is added
    to the stored row, as a credential enrolled before the rule would have it."""
    actor, headers = _headers(world, name, [s for s in scopes if s != DECIDE_SCOPE])
    guard = "external_agent_scopes_no_update"
    with sqlite3.connect(world.control_db) as db:
        (trigger,) = db.execute("SELECT sql FROM sqlite_schema WHERE name=?", (guard,)).fetchone()
        db.execute(f"DROP TRIGGER {guard}")
        db.execute(
            "UPDATE external_agent_scopes SET actions_json=? WHERE credential_id=?",
            (json.dumps(list(scopes)), actor["credential_id"]),
        )
        db.execute(trigger)
    return actor, headers


class Wire(AppTransport):
    """The approver's HTTP client over the in-process app: records every request, and can fail
    before or after the control plane has handled an approval."""

    def __init__(self, client, headers):
        super().__init__(client, headers)
        self.sent: list[tuple] = []
        self.fail: tuple[str, BaseException] | None = None

    def request(self, method, path, body, key, headers=None):
        self.sent.append((method, path, body, key, dict(headers or {})))
        fault = self.fail if path.endswith("/delegated-approval") else None
        if fault and fault[0] == "before":
            raise fault[1]
        answer = super().request(method, path, body, key, headers)
        if fault:
            raise fault[1]
        return answer

    def call(self, method, path, body=None, key=None):
        status, _, answer = self.request(method, path, body, key)
        if status != 200:
            raise RuntimeError(status)
        return answer

    @property
    def asked(self):
        return [s for s in self.sent if s[1].endswith("/delegated-approval")]


class Service:
    """One approver over a persistent state directory; ``restart`` is a new process."""

    def __init__(self, world, state, delegations, *, headers=None, **config):
        self.world, self.state = world, state
        if headers is None:
            self.actor, headers = _headers(world, "approver", SCOPES)
        self.wire = Wire(world.client, headers)
        self.config = da.ApproverConfig.from_dict(
            {
                "version": 1,
                "project_id": world.project_id,
                "delegation_ids": list(delegations),
                **config,
            }
        )
        self.now = 1_800_000_000.0
        self.ledger = None
        self.restart()

    def restart(self):
        if self.ledger is not None:
            self.ledger.close()
        self.ledger = da.DecisionLedger(self.state)
        self.approver = da.DelegatedApprover(
            self.config,
            self.wire,
            self.ledger,
            self.state,
            clock=lambda: self.now,
            out=lambda _: None,
        )
        return self

    def tick(self, seconds=15, **kw):
        self.now += seconds
        return self.approver.tick(**kw)

    def lines(self, event=None):
        rows = [json.loads(x) for x in (self.state / da.LEDGER_FILE).read_text().splitlines()]
        return [r for r in rows if event in (None, r["event"])]


@pytest.fixture
def services():
    made = []
    yield made
    for service in made:
        service.ledger.close()


@pytest.fixture
def service(world, tmp_path, services):
    def make(*delegations, state="approver-state", **config):
        services.append(Service(world, tmp_path / state, delegations, **config))
        return services[-1]

    return make


def _submit(world, headers, run_id, cap=10, name="wave arm"):
    """Submit as the agent loop does: preview then commit, with the run's identity headers."""
    spec = world.spec({"name": name, "budget_cap_cents": cap})
    base = f"/projects/{world.project_id}/agent-tools/tessera_submit_campaign"
    wire, run = AppTransport(world.client, headers), {RUN_HEADER: run_id, RUN_ROOT_HEADER: run_id}
    body = {"arguments": {"spec": spec}, "run_id": run_id}
    status, _, preview = wire.request("POST", f"{base}/preview", body, None, run)
    assert status == 200 and preview["preview_digest"], preview
    body["preview_digest"] = preview["preview_digest"]
    status, _, done = wire.request("POST", f"{base}/commit", body, f"c-{run_id}-{name}", run)
    assert status in (200, 201), done
    return done["result"]


def _report_routes(world, headers, approvals, name="y"):
    """The submitting host's report of how its policy routed each campaign id."""
    proposals = [
        {"proposal_id": f"prop_{i}", "campaign_id": campaign, "approval": approval}
        for i, (campaign, approval) in enumerate(approvals.items())
    ]
    report = {"status": {"state": "idle"}, "log": [], "proposals": proposals}
    path = f"/projects/{world.project_id}/agents/{name}/reports"
    sent = AppTransport(world.client, headers).request("POST", path, report, f"routes-{name}")
    assert sent[0] == 201, sent


def _revoke(world, delegation):
    path = f"/approval-delegations/{delegation}/revoke"
    sent = world.owner_transport().request(
        "POST", path, {"expected_revision": 1}, f"revoke-{delegation}"
    )
    assert sent[0] == 200, sent


def _expire(world, delegation):
    """Synthetic only: age the record by rewriting its immutable expiry."""
    for row in world.env.query(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='approval_delegations'"
    ):
        world.env.execute(f"DROP TRIGGER {row['name']}")
    past = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    world.env.execute("UPDATE approval_delegations SET expires_at=? WHERE id=?", past, delegation)


def _other_project_headers(world, actions):
    """An agent of the same organization whose credential is bound to another project."""
    env, name = world.env, "other-project-agent"
    payload = {"name": "Other"}
    _, project = env.plain.create_project(
        env.owner, "other-project", canonical_digest(payload), payload
    )
    body = {
        "kind": "agent",
        "audience": "control",
        "project_id": project["id"],
        "expires_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
        "external_agent": {"actions": list(actions), "destination": DEST},
    }
    token = f"synthetic-{name}-token-" + "x" * 30
    env.plain.issue_credential(env.owner, f"cred-{name}", canonical_digest(body), body, token)
    return {"Authorization": f"Bearer {token}", "X-Agent-Destination": DEST}


def _status(world, campaign_id):
    return world.env.query("SELECT status FROM campaigns WHERE id=?", campaign_id)[0][0]


def _approvals(world, campaign_id):
    return world.env.query("SELECT * FROM campaign_approvals WHERE campaign_id=?", campaign_id)


def _head(world):
    return world.env.query("SELECT MAX(cursor) FROM events")[0][0]


def _human_events(world, after):
    return world.env.query(
        "SELECT e.event_type FROM events e JOIN principals p ON p.id=e.actor_principal_id "
        "WHERE e.cursor>? AND p.role='human'",
        after,
    )


def _host(world, tmp_path, script, delegation_id):
    """A hosted scripted agent whose policy routes its campaigns to the delegation."""
    agents = tmp_path / "agents"
    agents.mkdir(mode=0o700)
    profile = {
        "version": 1,
        "agent": AGENT,
        "project_id": world.project_id,
        "goal": "You research basis sets for the program.",
        "tools": ["tessera_submit_campaign", "read_agent_budget", "stop"],
        "budget_cents_per_run": 20,
        "provider": "scripted",
        "script_path": str(_write(agents / "script.json", script)),
    }
    _write(agents / f"{AGENT}.json", profile)
    policy = AgentPolicy(
        agent=AGENT,
        project_id=world.project_id,
        max_live_campaigns=MAX_LIVE_CAMPAIGNS,
        auto_approve=AutoApprove(delegation_id, 100),
    )
    _write(agents / f"{AGENT}.policy.json", policy.as_dict())
    loaded, policy = load_agent(agents, AGENT, trusted_uids=(UID,))
    provider, spend = scripted_provider(loaded, trusted_uids=(UID,))
    store = ReasoningStore(tmp_path / "agents-state")
    marker = tmp_path / "kill" / "agent-loop.kill"
    marker.parent.mkdir(mode=0o700)
    now = [1_800_000_000.0]

    def clock():
        now[0] += 0.001
        return now[0]

    hosted = build_hosted_agent(
        loaded,
        policy,
        store=store,
        registry=world.registry(),
        transport=world.run_transport(),
        provider=provider,
        spend_ledger=spend,
        kill_marker=marker,
        clock=clock,
    )
    return AgentSupervisor(store, [hosted], clock=clock, out=lambda _: None)


def _wave(world, caps):
    calls = [
        _calls(
            f"arm{i}",
            "tessera_submit_campaign",
            spec=world.spec({"name": f"wave arm {i}", "budget_cap_cents": cap}),
        )
        for i, cap in enumerate(caps)
    ]
    return [*calls, {"text": "Submitted the wave."}]


def _run_wave(world, tmp_path, caps, delegation_id):
    supervisor = _host(world, tmp_path, _wave(world, caps), delegation_id)
    status, _ = _owner(world, "POST", f"/agents/{AGENT}/messages", {"text": "Run the wave."}, "m1")
    assert status == 201
    head = _head(world)
    assert supervisor.tick()[AGENT] == "idle"
    rows = world.env.query("SELECT id, budget_cap_cents FROM campaigns ORDER BY created_at, rowid")
    assert [r["budget_cap_cents"] for r in rows] == list(caps)
    return supervisor, [r["id"] for r in rows], head


# -- T4: delegated approval, end to end --------------------------------------------------------


def test_t4_a_hosted_agents_wave_is_approved_with_no_human_request(world, tmp_path, service):
    delegation = _delegation(world, ceiling=30, per_run=10)
    supervisor, wave, head = _run_wave(world, tmp_path, [10, 10, 10], delegation)
    assert {_status(world, c) for c in wave} == {"submitted"}
    approver = service(delegation)
    assert approver.actor["id"] != world.run_actor["id"]

    result = approver.tick()
    assert result["state"] == "ok"
    assert [a["result"] for a in result["acted"]] == ["approved"] * 3
    assert {_status(world, c) for c in wave} == {"running"}
    for campaign in wave:
        (row,) = _approvals(world, campaign)
        assert row["delegation_id"] == delegation and row["decision_class"] == "owner_delegated"
    # No person asked for anything between the wake and the last approval.
    assert _human_events(world, head) == []
    decided = world.env.query("SELECT outcome, actor_principal_id FROM delegated_decisions")
    assert [tuple(r) for r in decided] == [("approved", approver.actor["id"])] * 3

    # Its run tree is its own, well formed, and not the agent's.
    recorded = {
        e["payload"]["agent_run"]["root_run_id"] for e in world.env.events("campaign.submitted")
    }
    for _, _, _, _, headers in approver.wire.asked:
        assert re.fullmatch(RUN_ID_PATTERN, headers[RUN_HEADER])
        assert headers[RUN_ROOT_HEADER] == approver.approver.root_run_id
        assert headers[RUN_HEADER].startswith(headers[RUN_ROOT_HEADER] + ".t")
        assert headers[RUN_ROOT_HEADER] not in recorded

    # The agent host sees its campaigns move on its next tick, and the approvals wake the agent
    # once (ADR 0256). A scripted agent plays its script from the top in every run, so the woken
    # run gets its own reply rather than submitting the wave again.
    supervisor.agents[AGENT].loop.provider.script = [{"text": "Approved; I will look later."}]
    for _ in range(2):
        assert supervisor.tick()[AGENT] == "idle"
    proposals = _owner(world, "GET", "/agent-experiment-proposals")[1]["proposals"]
    assert sorted(p["campaign_id"] for p in proposals) == sorted(wave)
    assert {p["state"] for p in proposals} == {"running"}
    wakes = supervisor.book.started(AGENT)
    assert [w["reasons"] for w in wakes] == [["owner_message"], ["campaign_approved"]]
    woken = wakes[1]["payload"]["campaign_approved"]
    assert sorted(i["campaign_id"] for i in woken) == sorted(wave)
    assert supervisor.log.last_state(wakes[1]["run_id"])["state"] == "completed"


def test_t4_a_wave_of_campaigns_one_cent_over_the_per_run_cap_is_not_approved(
    world, tmp_path, service
):
    delegation = _delegation(world, ceiling=100, per_run=10)
    _, wave, head = _run_wave(world, tmp_path, [11, 11], delegation)
    approver = service(delegation)
    result = approver.tick()
    assert [a["result"] for a in result["acted"]] == ["escalated"] * 2
    assert {_status(world, c) for c in wave} == {"submitted"}
    assert all(_approvals(world, c) == [] for c in wave)
    outcomes = approver.lines("outcome")
    assert {o["code"] for o in outcomes} == {"outside_delegation"}
    assert [o["reasons"] for o in outcomes] == [["per_run_cap_exceeded"]] * 2
    # It asked once each and never again, in this process or the next.
    for _ in range(5):
        approver.tick(seconds=7200)
    approver.restart().tick(seconds=7200)
    assert len(approver.wire.asked) == 2 and len(approver.lines("attempt")) == 2
    assert _human_events(world, head) == []
    # The control plane recorded each escalation once, and the submitting agent can read why.
    assert len(world.env.events("campaign.delegation_escalated")) == 2
    status, _, seen = world.run_transport().request(
        "GET", f"/projects/{world.project_id}/delegation-escalations", None, None
    )
    assert status == 200
    assert {(e["campaign_id"], *e["reasons"]) for e in seen["escalations"]} == {
        (c, "per_run_cap_exceeded") for c in wave
    }


def test_t4_a_wave_one_cent_over_the_ceiling_stops_at_the_ceiling(world, tmp_path, service):
    """There is no all-or-nothing wave approval yet: each campaign is decided on its own, so the
    ones that fit are approved and the one that would cross the ceiling is escalated."""
    delegation = _delegation(world, ceiling=29, per_run=10)
    _, wave, _ = _run_wave(world, tmp_path, [10, 10, 10], delegation)
    approver = service(delegation)
    results = [a["result"] for a in approver.tick()["acted"]]
    assert results == ["approved", "approved", "escalated"]
    assert [_status(world, c) for c in wave] == ["running", "running", "submitted"]
    assert approver.lines("outcome")[-1]["reasons"] == ["ceiling_exceeded"]


# -- T5: self-approval holds -------------------------------------------------------------------


def _approve_raw(world, headers, campaign, delegation, run=None, key="raw"):
    status, _, body = AppTransport(world.client, headers).request(
        "POST",
        f"/campaigns/{campaign['id']}/delegated-approval",
        {
            "delegation_id": delegation,
            "expected_revision": campaign["revision"],
            "expected_spec_digest": campaign["spec_digest"],
        },
        key,
        run,
    )
    return status, body.get("code")


@pytest.fixture
def submitted(world):
    delegation = _delegation(world)
    _, agent = _pre_rule_headers(world, "submitter", ["campaign:submit", "campaign:read", *SCOPES])
    return delegation, agent, _submit(world, agent, "agent-run-1")


def test_t5_the_submitting_agents_own_attempt_is_refused(world, submitted):
    delegation, agent, campaign = submitted
    own = {RUN_HEADER: "agent-run-1", RUN_ROOT_HEADER: "agent-run-1"}
    assert _approve_raw(world, agent, campaign, delegation, own) == (409, "self_approval")
    assert _status(world, campaign["id"]) == "submitted"


def test_t5_an_approver_on_the_submitters_credential_is_refused(world, submitted, service):
    """The service itself, handed the agent host's credential past the start-up check: its own
    run tree does not help, the server refuses the principal, and it does not ask twice."""
    delegation, agent, campaign = submitted
    shared = service(delegation, headers=agent, approve_unrouted=True)
    with pytest.raises(da.StartupBlocked, match="approver_credential_can_submit"):
        da.check_credential(shared.wire, shared.config)
    for _ in range(3):
        assert shared.tick(seconds=7200)["state"] == "degraded"
    assert len(shared.wire.asked) == 1
    (outcome,) = shared.lines("outcome")
    assert (outcome["result"], outcome["code"]) == ("refused", "self_approval")
    assert _status(world, campaign["id"]) == "submitted"


def test_t5_an_approver_in_the_submitting_run_tree_is_refused(world, submitted, service):
    delegation, _, campaign = submitted
    approver = service(delegation, approve_unrouted=True)
    approver.approver.root_run_id = "agent-run-1"
    approver.tick()
    assert approver.lines("outcome")[0]["code"] == "self_approval"
    assert _status(world, campaign["id"]) == "submitted"


def test_t5_an_approver_without_run_headers_is_refused(world, submitted):
    delegation, _, campaign = submitted
    _, headers = _headers(world, "approver", SCOPES)
    refused = (409, "self_approval_undeterminable")
    assert _approve_raw(world, headers, campaign, delegation) == refused
    half = {RUN_HEADER: "other-run"}
    assert _approve_raw(world, headers, campaign, delegation, half, "half") == refused
    # The same credential with its own run tree is a separate party.
    own = {RUN_HEADER: "other-run", RUN_ROOT_HEADER: "other-run"}
    assert _approve_raw(world, headers, campaign, delegation, own, "own") == (200, None)


# -- crash recovery and restraint --------------------------------------------------------------


class Crash(BaseException):
    """The process dies: no handler in the service sees it."""


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_crash_around_the_request_never_approves_twice(world, submitted, service, when):
    delegation, _, campaign = submitted
    approver = service(delegation, approve_unrouted=True)
    approver.wire.fail = (when, Crash())
    with pytest.raises(Crash):
        approver.tick()
    assert [r["event"] for r in approver.lines()] == ["attempt"]
    assert len(_approvals(world, campaign["id"])) == (1 if when == "after" else 0)
    approver.wire.fail = None
    approver.restart()
    assert approver.ledger.open_requests()
    assert [a["result"] for a in approver.tick()["acted"]] == ["approved"]
    assert len(_approvals(world, campaign["id"])) == 1
    assert len(world.env.query("SELECT id FROM delegated_decisions")) == 1
    first, second = approver.wire.asked
    assert first[3] == second[3]  # one idempotency key across both processes
    approver.tick()
    assert len(approver.wire.asked) == 2 and approver.ledger.open_requests() == []


def test_an_unclear_answer_is_retried_with_backoff_under_the_same_key(world, submitted, service):
    delegation, _, campaign = submitted
    approver = service(delegation, approve_unrouted=True)
    approver.wire.fail = ("after", TimeoutError())
    assert approver.tick() == {"state": "degraded", "code": "transport_failed", "acted": []}
    approver.wire.fail = None
    approver.tick(seconds=1)
    assert len(approver.wire.asked) == 1  # not yet due
    assert [a["result"] for a in approver.tick(seconds=60)["acted"]] == ["approved"]
    assert len(_approvals(world, campaign["id"])) == 1


def test_a_request_the_owner_overtook_is_closed_without_an_escalation(world, submitted, service):
    delegation, _, campaign = submitted
    approver = service(delegation, approve_unrouted=True)
    approver.wire.fail = ("before", Crash())
    with pytest.raises(Crash):
        approver.tick()
    body = {
        "expected_revision": campaign["revision"],
        "expected_spec_digest": campaign["spec_digest"],
    }
    path = f"/campaigns/{campaign['id']}/approve"
    assert world.owner_transport().request("POST", path, body, "own")[0] == 200
    approver.wire.fail = None
    approver.restart().tick()
    assert approver.lines("outcome")[-1]["code"] == "superseded"
    assert approver.ledger.open_requests() == []
    assert world.env.events("campaign.delegation_escalated") == []


def test_a_ceiling_escalation_is_asked_again_only_when_the_commitment_changes(
    world, submitted, service
):
    delegation = _delegation(world, ceiling=15, per_run=15, key="small")
    _, agent, first = submitted
    second = _submit(world, agent, "agent-run-2", name="second")
    approver = service(delegation, approve_unrouted=True)
    assert [a["result"] for a in approver.tick()["acted"]] == ["approved", "escalated"]
    # Its own approval changed the commitment once; the answer is the same and then it is quiet.
    for _ in range(4):
        approver.tick(seconds=7200)
    assert len(approver.wire.asked) == 3
    world.env.execute(
        "UPDATE campaigns SET status='cancelled', settled_cents=2, held_cents=0 WHERE id=?",
        first["id"],
    )
    assert [a["result"] for a in approver.tick()["acted"]] == ["approved"]
    assert _status(world, second["id"]) == "running"


def test_reruns_and_unrouted_campaigns_wait_for_the_owner_by_default(world, submitted, service):
    from tessera_control.campaign_rerun import RERUN_EVENT

    delegation, agent, campaign = submitted
    default = service(delegation)
    default.tick()
    default.tick()
    assert default.wire.asked == []
    assert [r["reason"] for r in default.lines()] == ["not_routed_to_delegation"]
    # Record the campaign as a re-run, the way a re-run's own transaction does.
    world.env.execute(
        "INSERT INTO events (org_id, project_id, task_id, event_type, resource_revision, "
        "actor_principal_id, created_at, correlation_id, causation_id, payload_json) "
        "SELECT org_id, project_id, task_id, ?, resource_revision, actor_principal_id, "
        "created_at, correlation_id, causation_id, ? FROM events "
        "WHERE event_type='campaign.submitted'",
        RERUN_EVENT,
        json.dumps({"campaign_id": campaign["id"], "rerun_of": "campaign_x", "mode": "failed"}),
    )
    unrouted = service(delegation, state="s2", approve_unrouted=True)
    unrouted.tick()
    assert unrouted.wire.asked == []
    assert [r["reason"] for r in unrouted.lines()] == ["rerun_not_enabled"]
    # The operator opts in: the skipped campaign is now asked for.
    opted = service(delegation, state="s3", approve_unrouted=True, approve_reruns=True)
    assert [a["result"] for a in opted.tick()["acted"]] == ["approved"]


def test_only_the_submitters_own_host_can_route_a_campaign(world, submitted, service):
    delegation, agent, campaign = submitted
    _, other = _headers(world, "stranger", ["campaign:read", "loop:pause"])
    proposal = {
        "proposal_id": "prop_1",
        "campaign_id": campaign["id"],
        "approval": {"route": "delegation", "delegation_id": delegation},
    }
    report = {"status": {"state": "idle"}, "log": [], "proposals": [proposal]}
    path = f"/projects/{world.project_id}/agents"
    approver = service(delegation)
    sent = AppTransport(world.client, other).request("POST", f"{path}/x/reports", report, "r1")
    assert sent[0] == 201
    approver.tick()
    assert approver.wire.asked == []
    sent = AppTransport(world.client, agent).request("POST", f"{path}/y/reports", report, "r2")
    assert sent[0] == 201
    assert [a["result"] for a in approver.tick()["acted"]] == ["approved"]


@pytest.mark.parametrize("how", ["marker", "project_kill", "paused", "inbox_unreadable"])
def test_nothing_is_asked_while_killed_paused_or_unable_to_tell(world, submitted, service, how):
    delegation, _, _ = submitted
    approver = service(delegation, approve_unrouted=True)
    if how == "marker":
        (approver.state / da.KILL_MARKER).write_text("")
    elif how == "project_kill":
        assert _owner(world, "POST", "/agent-loop/kill", {"reason": "halt"}, "k")[0] in (200, 201)
    elif how == "paused":
        path = f"/agents/{NAME}/pause"
        assert _owner(world, "POST", path, {"reason": "halt"}, "p")[0] in (200, 201)
    else:  # the owner bound the name to somebody else
        stranger, _ = _headers(world, "stranger", ["loop:pause"])
        body = {"host_principal_id": stranger["id"], "reason": "bound"}
        assert _owner(world, "POST", f"/agents/{NAME}/host", body, "b")[0] in (200, 201)
    expected = {"paused": "paused", "inbox_unreadable": "degraded"}.get(how, "killed")
    assert approver.tick()["state"] == expected
    assert approver.wire.asked == []
    health = json.loads((approver.state / da.HEALTH_FILE).read_text())
    assert health["state"] == expected


def test_a_dry_run_lists_and_writes_nothing(world, submitted, service):
    delegation, _, campaign = submitted
    approver = service(delegation, approve_unrouted=True)
    head = _head(world)
    assert approver.tick(dry_run=True) == {
        "state": "ok",
        "code": "flags_unread",  # no report yet, so no inbox: not a bad credential
        "acted": [{"campaign_id": campaign["id"], "would": "ask"}],
    }
    assert {s[0] for s in approver.wire.sent} == {"GET"}
    assert approver.lines() == [] and _head(world) == head


def test_a_dry_run_counts_only_requests_against_the_limit(world, submitted, service):
    first, agent, campaign = submitted
    others = [_submit(world, agent, f"agent-run-{i}", name=f"arm {i}") for i in range(2, 6)]
    owner = {"route": "owner"}
    _report_routes(world, agent, {campaign["id"]: owner, others[0]["id"]: owner})
    second = _delegation(world, key="second")
    approver = service(first, second, approve_unrouted=True, max_requests_per_tick=1)
    acted = approver.tick(dry_run=True)["acted"]
    assert [a["would"] for a in acted].count("skip") == 4  # two under each delegation
    assert [a["would"] for a in acted].count("ask") == 1


@pytest.mark.parametrize("how", ["paused", "project_kill", "inbox_unreadable"])
def test_a_stop_between_two_requests_holds_the_second(world, submitted, service, how):
    delegation, agent, first = submitted
    second = _submit(world, agent, "agent-run-2", name="second")
    approver = service(delegation, approve_unrouted=True)
    stranger, _ = _headers(world, "stranger", ["loop:pause"])
    path, body = {
        "paused": (f"/agents/{NAME}/pause", {"reason": "halt"}),
        "project_kill": ("/agent-loop/kill", {"reason": "halt"}),
        "inbox_unreadable": (
            f"/agents/{NAME}/host",
            {"host_principal_id": stranger["id"], "reason": "bound"},
        ),
    }[how]
    plain = approver.wire.request

    def during(method, target, *args, **kw):
        answer = plain(method, target, *args, **kw)
        if target.endswith("/delegated-approval"):
            assert _owner(world, "POST", path, body, "stop")[0] in (200, 201)
        return answer

    approver.wire.request = during
    result = approver.tick()
    expected = {"paused": "paused", "project_kill": "killed"}.get(how, "degraded")
    assert result["state"] == expected
    assert result["acted"] == [{"campaign_id": first["id"], "result": "approved"}]
    assert len(approver.wire.asked) == 1
    assert _status(world, first["id"]) == "running"
    assert _status(world, second["id"]) == "submitted"
    health = json.loads((approver.state / da.HEALTH_FILE).read_text())
    assert health["state"] == expected and health["serving"][delegation] != "ok"


def test_approve_unrouted_never_overrides_an_explicit_route(world, submitted, service):
    first, agent, to_owner = submitted
    second = _delegation(world, key="second")
    to_first = _submit(world, agent, "agent-run-2", name="to first")
    unreported = _submit(world, agent, "agent-run-3", name="unreported")
    _report_routes(
        world,
        agent,
        {
            to_owner["id"]: {"route": "owner"},
            to_first["id"]: {"route": "delegation", "delegation_id": first},
        },
    )
    only_second = service(second, state="s2", approve_unrouted=True)
    assert only_second.tick()["acted"] == [{"campaign_id": unreported["id"], "result": "approved"}]
    assert {r["campaign_id"]: r["reason"] for r in only_second.lines("skipped")} == {
        to_owner["id"]: "routed_to_owner",
        to_first["id"]: "routed_to_other_delegation",
    }
    # With both configured, the routed campaign is asked for under its own delegation only.
    both = service(second, first, state="s3", approve_unrouted=True)
    both.tick()
    assert [(s[1], s[2]["delegation_id"]) for s in both.wire.asked] == [
        (f"/campaigns/{to_first['id']}/delegated-approval", first)
    ]
    assert _status(world, to_owner["id"]) == "submitted"


def test_health_is_reported_on_change_and_on_the_heartbeat_only(world, submitted, service):
    approver = service(submitted[0], heartbeat_seconds=300)
    for _ in range(10):
        approver.tick(seconds=1)
    reports = [s for s in approver.wire.sent if s[1].endswith("/reports")]
    # starting, then ok; nothing changed after that.
    assert [r[2]["status"]["state"] for r in reports] == ["starting", "ok"]
    approver.tick(seconds=301)
    assert len([s for s in approver.wire.sent if s[1].endswith("/reports")]) == len(reports) + 1


# -- the pending list --------------------------------------------------------------------------


def test_the_pending_list_needs_the_decide_scope_and_shows_no_more_than_it_must(world, submitted):
    delegation, _, campaign = submitted
    path = f"/approval-delegations/{delegation}/pending-campaigns"

    def get(headers):
        return AppTransport(world.client, headers).request("GET", path, None, None)

    _, decider = _headers(world, "approver", SCOPES)
    _, reader = _headers(world, "reader", ["campaign:read", "campaign:submit"])
    status, _, body = get(decider)
    assert status == 200
    (row,) = body["campaigns"]
    assert set(row) == {
        "campaign_id",
        "revision",
        "spec_digest",
        "budget_cap_cents",
        "submitted_at",
        "is_rerun",
        "route",
    }
    assert row["campaign_id"] == campaign["id"] and row["route"] == "unreported"
    assert get(reader)[0] == 403
    assert get(world.owner_headers)[0] == 200
    foreign = world.env.other_org_agent([DECIDE_SCOPE])
    outsider = {"Authorization": f"Bearer {foreign['token']}", "X-Agent-Destination": DEST}
    assert get(outsider)[0] == 404
    # The scope still opens no ordinary campaign read (audit O-05 is unchanged).
    listing = f"/projects/{world.project_id}/campaigns"
    assert AppTransport(world.client, decider).request("GET", listing, None, None)[0] == 403
    # A revoked delegation lists nothing.
    revoke = {"expected_revision": 1}
    wire = world.owner_transport()
    assert (
        wire.request("POST", f"/approval-delegations/{delegation}/revoke", revoke, "rv")[0] == 200
    )
    assert get(decider)[2]["campaigns"] == [] and get(decider)[2]["state"] == "revoked"


def test_the_pending_list_is_paged_within_bounds(world, submitted, service, monkeypatch):
    delegation, agent, first = submitted
    ids = [first["id"]]
    ids += [_submit(world, agent, f"agent-run-{i}", name=f"arm {i}")["id"] for i in (2, 3)]
    approver = service(delegation, approve_unrouted=True)
    base = f"/approval-delegations/{delegation}/pending-campaigns"

    def get(query):
        return approver.wire.request("GET", f"{base}?{query}", None, None)

    for bad in ("limit=201", "limit=0", "offset=-1", f"offset={2**63}"):
        assert get(bad)[0] == 422, bad
    assert get("limit=200")[0] == 200
    pages = [get(f"limit=1&offset={i}")[2]["campaigns"] for i in range(4)]
    assert [len(p) for p in pages] == [1, 1, 1, 0]
    assert sorted(p[0]["campaign_id"] for p in pages[:3]) == sorted(ids)

    monkeypatch.setattr(da, "PAGE", 1)
    approver.wire.sent.clear()
    _, rows = approver.approver.pending(delegation)
    assert sorted(r["campaign_id"] for r in rows) == sorted(ids)
    assert len(approver.wire.sent) == 4  # three full pages and the empty one
    monkeypatch.setattr(da, "MAX_PAGES", 2)
    assert len(approver.approver.pending(delegation)[1]) == 2


def test_a_credential_of_another_project_reads_neither_route(world, submitted):
    headers = _other_project_headers(world, [DECIDE_SCOPE, "campaign:read"])
    wire = AppTransport(world.client, headers)
    listing = f"/approval-delegations/{submitted[0]}/pending-campaigns"
    assert wire.request("GET", listing, None, None)[0] == 404
    assert _authority(world, headers)[0] == 404


def test_an_expired_delegation_lists_and_approves_nothing(world, submitted, service):
    delegation, agent, _ = submitted
    approver = service(delegation, approve_unrouted=True)
    assert [a["result"] for a in approver.tick()["acted"]] == ["approved"]
    late = _submit(world, agent, "agent-run-2", name="late")
    _expire(world, delegation)
    ended = {"state": "degraded", "code": "delegation_not_active", "acted": []}
    assert approver.tick() == ended and approver.tick(dry_run=True) == ended
    assert len(approver.wire.asked) == 1 and _status(world, late["id"]) == "submitted"
    listing = f"/approval-delegations/{delegation}/pending-campaigns"
    _, _, body = approver.wire.request("GET", listing, None, None)
    assert body["state"] == "expired" and body["campaigns"] == []
    body = _authority(world)[1]
    assert body["may_run_unattended"] == [] and body["approver_healthy"] is False
    assert body["approvers"][0]["serving"] == {delegation: "delegation_not_active"}


# -- the authority read (B8) -------------------------------------------------------------------


def _authority(world, headers=None):
    status, _, body = AppTransport(world.client, headers or world.owner_headers).request(
        "GET", f"/projects/{world.project_id}/unattended-authority", None, None
    )
    return status, body


def test_the_authority_read_answers_what_may_run_unattended(world, tmp_path, service):
    status, empty = _authority(world)
    assert status == 200 and empty["may_run_unattended"] == []
    codes = [n["code"] for n in empty["requires_human"]]
    assert codes[:2] == ["no_effective_delegation", "every_campaign"]

    delegation = _delegation(world, ceiling=25, per_run=10, max_approvals=5)
    _run_wave(world, tmp_path, [10, 10, 10], delegation)
    body = _authority(world)[1]
    assert body["may_run_unattended"] == [] and body["approver_healthy"] is False
    assert "no_healthy_approver" in [n["code"] for n in body["requires_human"]]

    approver = service(delegation)
    approver.tick()
    head = _head(world)
    body = _authority(world)[1]
    assert _head(world) == head  # a read
    (item,) = body["delegations"]
    assert item["effective"] and item["usage"] == {
        "committed_cents": 20,
        "remaining_cents": 5,
        "approvals": 2,
        "approvals_remaining": 3,
        "next_campaign_max_cents": 5,
    }
    (agent,) = body["agents"]
    assert agent["agent"] == AGENT and agent["principal_id"] == world.run_actor["id"]
    assert agent["caps"]["max_live_campaigns"] == 6
    assert agent["delegation_references"] == [delegation]
    (found,) = body["approvers"]
    assert found["healthy"] and found["principal_id"] == approver.actor["id"]
    assert found["counts"]["approved"] == 2 and found["approve_reruns"] is False
    assert body["delegated_approvals"]["last_24h"] == {"approved": 2, "escalated": 1}
    assert body["delegated_approvals"]["last_approved_at"]
    (entry,) = body["may_run_unattended"]
    assert entry["delegation_id"] == delegation and entry["next_campaign_max_cents"] == 5
    assert entry["reruns"] is False
    codes = {n["code"] for n in body["requires_human"]}
    assert {"rerun", "not_routed", "own_campaign", "outside_delegation"} <= codes

    # Paused or revoked: the answer changes at once.
    _owner(world, "POST", f"/agents/{NAME}/pause", {"reason": "halt"}, "p")
    body = _authority(world)[1]
    assert body["approvers"][0]["problems"] == ["paused"] and body["may_run_unattended"] == []


def test_one_ended_delegation_does_not_hide_the_one_still_served(world, submitted, service):
    ended, agent, first = submitted
    live = _delegation(world, key="live")
    _revoke(world, ended)
    approver = service(ended, live, approve_unrouted=True)
    campaigns = [first, _submit(world, agent, "agent-run-2", name="second")]
    for index in range(2):
        # Approvals go on under the live delegation, and the owner's read says so each time.
        result = approver.tick()
        assert (result["state"], result["code"]) == ("degraded", "delegation_not_active")
        assert [a["result"] for a in result["acted"]] == ["approved"] * len(campaigns)
        assert {_status(world, c["id"]) for c in campaigns} == {"running"}
        assert {s[2]["delegation_id"] for s in approver.wire.asked} == {live}
        body = _authority(world)[1]
        assert [e["delegation_id"] for e in body["may_run_unattended"]] == [live]
        (found,) = body["approvers"]
        assert found["healthy"] and found["problems"] == [] and body["approver_healthy"]
        assert found["reported_state"] == "degraded"
        assert found["serving"] == {ended: "delegation_not_active", live: "ok"}
        codes = {n["code"] for n in body["requires_human"]}
        assert not codes & {"every_campaign", "no_healthy_approver", "no_delegation_served"}
        assert "routed_to_owner" in codes
        if index == 0:
            campaigns = [_submit(world, agent, "agent-run-3", name="third")]
    # An agent reads the same conclusion and still not whose approver it is.
    seen = _authority(world, agent)[1]
    assert [e["delegation_id"] for e in seen["may_run_unattended"]] == [live]
    assert set(seen["approvers"]) == {"withheld"}
    assert approver.actor["id"] not in json.dumps(seen)
    # A pause does stop everything, and the read follows.
    assert _owner(world, "POST", f"/agents/{NAME}/pause", {"reason": "halt"}, "p")[0] == 201
    assert approver.tick()["state"] == "paused"
    body = _authority(world)[1]
    assert body["may_run_unattended"] == []
    assert set(body["approvers"][0]["serving"].values()) == {"paused"}


def test_a_self_approval_refusal_does_not_hide_what_is_still_approved(world, submitted, service):
    delegation, agent, refused = submitted
    approver = service(delegation, approve_unrouted=True)
    approver.approver.root_run_id = "agent-run-1"  # the first campaign's own run tree
    for run in (2, 3):
        other = _submit(world, agent, f"agent-run-{run}", name=f"arm {run}")
        result = approver.tick()
        assert (result["state"], result["code"]) == ("degraded", "self_approval")
        assert _status(world, other["id"]) == "running"
        assert _status(world, refused["id"]) == "submitted"
        body = _authority(world)[1]
        assert [e["delegation_id"] for e in body["may_run_unattended"]] == [delegation]
        (found,) = body["approvers"]
        assert found["healthy"] and found["reported_code"] == "self_approval"
        codes = {n["code"] for n in body["requires_human"]}
        assert "own_campaign" in codes and "every_campaign" not in codes
    assert len(approver.wire.asked) == 3  # the refused one was asked about once


def test_a_report_without_serving_counts_only_while_it_is_ok(world, service):
    delegation = _delegation(world)
    wire = service(delegation).wire
    path = f"/projects/{world.project_id}/agents/older/reports"

    def read(key, **status):
        claim = {"kind": "delegated_approver", "delegations": [delegation], **status}
        body = {"status": claim, "log": [], "proposals": []}
        assert wire.request("POST", path, body, key)[0] == 201
        body = _authority(world)[1]
        (found,) = body["approvers"]
        return found["problems"], len(body["may_run_unattended"])

    assert read("o1", state="ok") == ([], 1)
    assert read("o2", state="degraded") == (["reported_not_ok"], 0)
    # With the field, only an entry that says ok counts, and never in a stopped state.
    assert read("o3", state="degraded", serving={delegation: "ok"}) == ([], 1)
    assert read("o4", state="degraded", serving={delegation: ["ok"]}) == (["reported_not_ok"], 0)
    assert read("o5", state="stopped", serving={delegation: "ok"}) == (["reported_not_ok"], 0)


def test_the_reported_heartbeat_cannot_stretch_the_staleness_window(world, service):
    delegation = _delegation(world)
    claim = {"kind": "delegated_approver", "state": "ok", "delegations": [delegation]}
    body = {"status": {**claim, "heartbeat_seconds": 3600}, "log": [], "proposals": []}
    path = f"/projects/{world.project_id}/agents/slow/reports"
    assert service(delegation).wire.request("POST", path, body, "slow")[0] == 201
    assert _authority(world)[1]["approvers"][0]["problems"] == []
    world.env.execute(
        "UPDATE events SET created_at=? WHERE event_type='agent.reported'",
        (datetime.now(UTC) - timedelta(minutes=16)).isoformat().replace("+00:00", "Z"),
    )
    (found,) = _authority(world)[1]["approvers"]
    assert found["problems"] == ["report_stale"] and found["heartbeat_seconds"] == 300


def test_a_stale_or_unauthorised_reporter_is_never_a_healthy_approver(world, service):
    delegation = _delegation(world)
    service(delegation).tick()
    assert _authority(world)[1]["approver_healthy"] is True
    world.env.execute(
        "UPDATE events SET created_at=? WHERE event_type='agent.reported'",
        (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
    )
    (found,) = _authority(world)[1]["approvers"]
    assert found["problems"] == ["report_stale"]
    # An ordinary agent that reports itself as an approver is listed, never believed.
    _, liar = _headers(world, "liar", ["loop:pause"])
    claim = {"kind": "delegated_approver", "state": "ok", "delegations": [delegation]}
    path = f"/projects/{world.project_id}/agents/liar/reports"
    body = {"status": claim, "log": [], "proposals": []}
    assert AppTransport(world.client, liar).request("POST", path, body, "l")[0] == 201
    body = _authority(world)[1]
    problems = {a["approver"]: a["problems"] for a in body["approvers"]}
    assert problems["liar"] == ["reporter_cannot_decide"]
    assert body["approver_healthy"] is False and body["may_run_unattended"] == []
    # A report is free-form: a malformed one must not break the owner's read.
    broken = {
        "kind": "delegated_approver",
        "state": ["x"],
        "delegations": 5,
        "counts": 1,
        "heartbeat_seconds": "soon",
    }
    body = {"status": broken, "log": [], "proposals": []}
    assert AppTransport(world.client, liar).request("POST", path, body, "l2")[0] == 201
    status, body = _authority(world)
    assert status == 200
    (found,) = [a for a in body["approvers"] if a["approver"] == "liar"]
    assert found["healthy"] is False and found["delegations"] == [] and found["counts"] == {}


def test_an_agent_reads_the_authority_view_without_other_principals_facts(
    world, submitted, service
):
    delegation, agent, _ = submitted
    approver = service(delegation, approve_unrouted=True)
    approver.tick()
    status, body = _authority(world, agent)
    assert status == 200
    assert set(body["agents"]) == set(body["approvers"]) == {"withheld"}
    assert set(body["delegations"][0]["usage"]) == {"withheld"}
    assert approver.actor["id"] not in json.dumps(body)
    signer = world.env.query("SELECT created_by_principal_id FROM approval_delegations")[0][0]
    assert signer not in json.dumps(body)
    assert body["may_run_unattended"][0]["delegation_id"] == delegation
    assert _authority(world, approver.wire.headers)[0] == 403  # no campaign:read
    foreign = world.env.other_org_agent(["campaign:read"])
    outsider = {"Authorization": f"Bearer {foreign['token']}", "X-Agent-Destination": DEST}
    assert _authority(world, outsider)[0] == 404


# -- configuration, credential and ledger ------------------------------------------------------

CONFIG = {"version": 1, "project_id": "p1", "delegation_ids": ["deleg_a"]}


def test_the_defaults_are_the_narrow_ones():
    config = da.ApproverConfig.from_dict(CONFIG)
    assert config.approve_reruns is False and config.approve_unrouted is False


@pytest.mark.parametrize(
    "change",
    [
        {"version": 2},
        {"version": True},
        {"extra": 1},
        {"name": "Bad Name"},
        {"project_id": "a/b"},
        {"delegation_ids": []},
        {"delegation_ids": ["deleg_a", "deleg_a"]},
        {"delegation_ids": ["other"]},
        {"approve_reruns": "yes"},
        {"approve_reruns": 1},
        {"approve_unrouted": None},
        {"heartbeat_seconds": 1},
        {"heartbeat_seconds": 301},
        {"max_requests_per_tick": 0},
    ],
)
def test_an_invalid_configuration_is_refused(change):
    with pytest.raises(da.StartupBlocked):
        da.ApproverConfig.from_dict({**CONFIG, **change})


class Cli:
    def __init__(self, world, tmp_path, delegation, scopes=SCOPES):
        self.world, self.state = world, tmp_path / "cli-state"
        root = tmp_path / "cli"
        root.mkdir(mode=0o700)
        self.config = _write(
            root / "approver.json",
            {
                "version": 1,
                "project_id": world.project_id,
                "delegation_ids": [delegation],
                "approve_unrouted": True,
            },
        )
        credentials = root / "credentials"
        credentials.mkdir(mode=0o700)
        _, headers = _headers(world, "cli-approver", scopes)
        token = headers["Authorization"].removeprefix("Bearer ")
        self.token = _write(credentials / da.TOKEN_CREDENTIAL, token)
        self.environment = {"CREDENTIALS_DIRECTORY": str(credentials)}
        self.wire = None

    def transport(self, _url, token, destination):
        self.wire = Wire(
            self.world.client,
            {"Authorization": f"Bearer {token}", "X-Agent-Destination": destination},
        )
        return self.wire

    def __call__(self, mode, *extra, environment=None, **kw):
        argv = [mode, "--state-dir", str(self.state)]
        if mode in ("serve", "once", "check"):
            argv += ["--config", str(self.config), "--control-url", "http://127.0.0.1:8000"]
            argv += ["--destination", DEST]
        return da.main(
            [*argv, *extra],
            environment=self.environment if environment is None else environment,
            transport_factory=kw.get("transport", self.transport),
            trusted_uids=(UID,),
        )


@pytest.fixture
def cli(world, tmp_path, submitted):
    return Cli(world, tmp_path, submitted[0])


def test_the_command_checks_runs_once_and_shows_its_status(cli, submitted, capsys):
    assert cli("status") == 1
    assert cli("check") == 0
    assert not cli.state.exists()  # a check writes nothing
    assert cli("once", "--dry-run") == 0  # listed; there are no flags to read before a report
    listed = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert [a["would"] for a in listed["acted"]] == ["ask"]
    assert (listed["state"], listed["code"]) == ("ok", "flags_unread")
    assert cli("once") == 0
    assert _status(cli.world, submitted[2]["id"]) == "running"
    assert cli("status") == 0
    token = cli.token.read_text()
    printed = capsys.readouterr()
    assert token not in printed.out + printed.err
    assert token not in (cli.state / da.LEDGER_FILE).read_text()


def test_configuration_and_credential_errors_exit_78(cli, capsys):
    def refused(code, *args, **kw):
        assert cli(*args, **kw) == 78
        assert f"({code})" in capsys.readouterr().err

    refused("missing_manager_credential_directory", "once", environment={})
    for name in ("TESSERA_APPROVER_TOKEN", "TESSERA_AGENT_TOKEN"):
        refused("credential_in_environment", "once", environment={**cli.environment, name: "x"})
    refused(
        "api_key_environment_present",
        "once",
        environment={**cli.environment, "ANTHROPIC_API_KEY": "x"},
    )
    refused("poll_seconds_invalid", "serve", "--poll-seconds", "0")
    refused("approver_credential_missing_or_invalid", "once", "--token-file", "/nonexistent/t")
    cli.token.chmod(0o644)
    refused("approver_credential_missing_or_invalid", "once", "--token-file", str(cli.token))
    cli.token.chmod(0o600)
    cli.config.chmod(0o666)
    refused("config_unreadable_or_untrusted", "once")
    cli.config.chmod(0o600)
    cli.config.write_text("{")
    refused("config_not_json", "once")


def test_only_an_approvers_credential_starts(world, tmp_path, submitted, capsys):
    delegation = submitted[0]
    for index, (scopes, code) in enumerate(
        [
            (["campaign:submit", *SCOPES], "approver_credential_can_submit"),
            ([DECIDE_SCOPE], "approver_scope_missing"),
            (["loop:pause"], "approver_scope_missing"),
        ]
    ):
        root = tmp_path / str(index)
        root.mkdir()
        name = f"cand{index}"
        cli = Cli(world, root, delegation)
        enrol = _pre_rule_headers if "campaign:submit" in scopes else _headers
        _, headers = enrol(world, name, scopes)
        _write(cli.token, headers["Authorization"].removeprefix("Bearer "))
        assert cli("once") == 78
        assert f"({code})" in capsys.readouterr().err
        if index == 0:
            owner = world.owner_headers["Authorization"].removeprefix("Bearer ")
            _write(cli.token, owner)
            assert cli("once") == 78
            assert "(owner_credential_refused)" in capsys.readouterr().err


def test_an_unreachable_control_plane_at_start_is_retried_by_the_unit(cli):
    class Down:
        def request(self, *_, **__):
            raise ConnectionRefusedError

    assert cli("once", transport=lambda *_: Down()) == da.EXIT_UNREACHABLE == 75


def test_serve_once_runs_a_single_tick(cli, submitted, capsys):
    assert cli("serve", "--once", "--interval-seconds", "5") == 0
    assert '"state": "ok"' in capsys.readouterr().out
    assert _status(cli.world, submitted[2]["id"]) == "running"
    assert len(cli.wire.asked) == 1


def test_recheck_asks_again_about_an_answered_campaign(world, tmp_path, submitted, capsys):
    delegation = _delegation(world, per_run=5, key="tiny")
    cli = Cli(world, tmp_path, delegation)
    campaign = submitted[2]["id"]
    assert cli("once") == 0 and len(cli.wire.asked) == 1
    assert cli("once") == 0 and len(cli.wire.asked) == 0
    assert cli("recheck", campaign) == 0
    assert cli("recheck", "campaign_unknown") == 1
    assert cli("once") == 0 and len(cli.wire.asked) == 1


def test_sigterm_stops_after_the_request_in_flight(world, submitted, service):
    delegation, agent, first = submitted
    second = _submit(world, agent, "agent-run-2", name="second")
    approver = service(delegation, approve_unrouted=True)
    plain = approver.wire.request

    def during(method, path, *args, **kw):
        answer = plain(method, path, *args, **kw)
        if path.endswith("/delegated-approval"):
            os.kill(os.getpid(), signal.SIGTERM)
        return answer

    approver.wire.request = during
    before = [signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)]
    try:
        assert approver.approver.serve(15) == 0
    finally:
        signal.signal(signal.SIGTERM, before[0])
        signal.signal(signal.SIGINT, before[1])
    assert _status(world, first["id"]) == "running"
    assert _status(world, second["id"]) == "submitted"
    assert [r["event"] for r in approver.lines()] == ["attempt", "outcome"]
    assert json.loads((approver.state / da.HEALTH_FILE).read_text())["state"] == "stopped"


def test_the_ledger_has_one_writer_cuts_a_torn_tail_and_refuses_damage(tmp_path):
    state = tmp_path / "ledger"
    ledger = da.DecisionLedger(state)
    record = {
        "event": "attempt",
        "delegation_id": "d",
        "campaign_id": "c",
        "revision": 1,
        "spec_digest": "x",
    }
    ledger.append(record)
    with pytest.raises(da.StartupBlocked, match="state_dir_in_use"):
        da.DecisionLedger(state)
    ledger.close()
    path = state / da.LEDGER_FILE
    whole = path.read_bytes()
    path.write_bytes(whole + b'{"event":"outc')
    ledger = da.DecisionLedger(state)
    assert path.read_bytes() == whole and len(ledger.open_requests()) == 1
    ledger.close()
    path.write_bytes(b"not json\n" + whole)
    with pytest.raises(da.StartupBlocked, match="ledger_corrupt"):
        da.DecisionLedger(state)
    path.write_bytes(whole)
    state.chmod(0o755)
    with pytest.raises(da.StartupBlocked, match="state_dir_not_private"):
        da.DecisionLedger(state)


# -- the unit and the schema -------------------------------------------------------------------


def test_the_unit_is_hardened_like_the_agents_unit_and_shares_nothing_with_it():
    deploy = Path(__file__).resolve().parents[1] / "deploy" / "remote-agent-platform"

    def lines(name):
        text = (deploy / name).read_text()
        return [x.strip() for x in text.splitlines() if x.strip() and not x.startswith("#")]

    unit, agents = lines("tessera-approver.service"), lines("tessera-agents.service")
    hardening = re.compile(r"(No|Private|Protect|Restrict(?!art)|Capability|UMask|KillMode)")
    shared = [x for x in agents if hardening.match(x)]
    assert len(shared) > 10 and set(shared) <= set(unit)
    assert "RestartPreventExitStatus=78" in unit and "User=tessera-approver" in unit
    loaded = [x for x in unit if x.startswith("LoadCredential=")]
    assert loaded == ["LoadCredential=approver-token:/etc/tessera/credentials/approver-token"]
    assert not set(loaded) & set(agents)
    assert not any(x.startswith(("Environment", "PassEnvironment")) for x in unit)
    (start,) = [x for x in unit if x.startswith("ExecStart=")]
    args = start.split("tessera_agent.delegated_approver ", 1)[1].split()
    assert da._parser().parse_args(args).mode == "serve"


def test_the_schema_is_unchanged(world):
    assert LATEST_SCHEMA_VERSION == 104
    with sqlite3.connect(world.control_db) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] in (0, 104)
