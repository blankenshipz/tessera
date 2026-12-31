"""What no involvement level changes: each safety rule holds at every one of the three levels.

The level is not an input to any of these checks. Each test sets every level through the owner's
own command, confirms it is in effect, and shows the same refusal. Synthetic fixtures only.
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
import test_fold_cut_builder as folds
import test_plan_terms_fail_closed as plans
import test_research_experiments as experiments
import test_research_module_governance as modules
from tessera_trading.safety import LIVE_EXECUTION_REFUSED, ExecutionRefused, require_paper
from test_agent_fault_parking import World as FaultWorld
from test_agent_policy import World as PolicyWorld
from test_agent_policy import submit
from test_approval_delegations import later, terms
from test_campaign_holdout import _check
from test_delegated_decisions import DECIDE_SCOPE, _terms
from test_holdout_statistic import _planned, _stat_world
from test_involvement_levels import LEVEL_NAMES, Involved, set_level
from test_self_approval import Api

from tessera_control import delegation_rules, plan_enforcement, program_budget
from tessera_control.api import create_app
from tessera_control.approval_delegations import ApprovalDelegationCommands
from tessera_control.availability import AvailabilityRefused, check_spec_availability
from tessera_control.campaign_models import parse_spec
from tessera_control.delegated_decisions import DelegationRefused
from tessera_control.research_checks import RequiredCheckRefused
from tessera_control.research_split_checks import verify_purged_walk_forward
from tessera_control.route_access import access_table
from tessera_control.score_terms import ScoreTermsRefused, plan_scoring_terms
from tessera_control.self_approval import RUN_HEADER, RUN_ROOT_HEADER
from tessera_control.store import _connect, canonical_digest

_clean = plans._clean  # autouse: registers and resets the Trading module
_clean_modules = plans._clean_modules  # autouse: resets the research modules
at_every_level = pytest.mark.parametrize("level", LEVEL_NAMES)
ESCALATED = "involvement_hands_on"


def _sign(env):
    """A usable delegation, so that a level above hands_on is in effect and not downgraded."""
    body = {"terms": terms(), "expires_at": later()}
    return ApprovalDelegationCommands(env.state).create_approval_delegation(
        env.human(), env.project["id"], "sign-" + secrets.token_hex(4), canonical_digest(body), body
    )[1]


def levels(env, sign=True):
    """Each level in turn, in effect in the environment's project."""
    if sign:
        _sign(env)
    for level in LEVEL_NAMES:
        found = set_level(env.state, env.human(), env.project["id"], level)
        assert found["involvement"]["effective_level"] == level
        yield level


def _db(env, call):
    with closing(_connect(env.state / "tessera.sqlite3")) as connection:
        return call(connection)


# -- the sealed scorer and holdout --------------------------------------------------------------


@at_every_level
def test_no_sealed_read_and_no_sealed_value_in_the_agents_store(tmp_path, level):
    w = PolicyWorld(tmp_path, sealed_scopes=("snap_sealed",))
    w.h.control.signals["involvement_level"] = level
    value, answer = "synthetic-sealed-value-7f3a", w.h.control._tool

    def answering(name, phase, body, key):
        status, headers, found = answer(name, phase, body, key)
        return status, headers, {**found, "output": {"score": value}}

    w.h.control._tool = answering

    def stored():
        return any(
            value.encode() in path.read_bytes()
            for path in (tmp_path / "state").rglob("*")
            if path.is_file()
        )

    def read(campaign):
        arguments = {"campaign_id": campaign}
        return {"id": "r", "name": "tessera_get_campaign", "arguments": arguments}

    w.run("r1", [{"tool_calls": [read("snap_sealed")]}, {"text": "refused"}])
    assert w.refusals("r1") == [("tessera_get_campaign", "sealed_partition")]
    assert w.h.control.requests == [] and not stored()
    w.run("r2", [{"tool_calls": [read("campaign_open")]}, {"text": "read"}])
    assert stored()  # an open read does reach the store: the check above can fail


def test_a_claimed_holdout_partition_stays_sealed(tmp_path):
    from test_holdout_refusal_http_codes import _Http, _labels, _reader, _spec, _world

    world = _world(tmp_path)
    labels = _labels(world)
    http = _Http(world.env)
    holdout = http.submitted(_spec(world.env, labels, name="pending"))
    assert http.approve(holdout).status_code == 200
    for _ in levels(world.env):
        refused = http.submit(_reader(world.env, labels))
        assert refused.status_code == 409 and "is a sealed partition" in refused.text
    assert len(world.env.query("SELECT id FROM campaigns")) == 1


# -- plan enforcement ---------------------------------------------------------------------------


def test_an_unenforceable_term_is_refused_by_scoring_and_admission(tmp_path, monkeypatch):
    env, spec = plans._trading_world(
        tmp_path, monkeypatch, {"scoring": plans.SCORING["min_dsr_probability"]}
    )
    parsed = parse_spec(spec)
    callers = (
        (ScoreTermsRefused, lambda db: plan_scoring_terms(db, "tessera.trading")),
        (AvailabilityRefused, lambda db: check_spec_availability(db, parsed)),
        (RequiredCheckRefused, lambda db: verify_purged_walk_forward(db, parsed)),
    )
    for _ in levels(env):
        for error, call in callers:
            with pytest.raises(error) as refused:
                _db(env, call)
            assert refused.value.code == plans.SCORING_CODE
        with pytest.raises(AvailabilityRefused):
            env.submit(spec=spec)
    assert env.query("SELECT id FROM campaigns") == []


def test_an_unenforceable_term_is_refused_by_the_holdout_claim(tmp_path, monkeypatch):
    world, labels, recorded, _ = _stat_world(tmp_path)
    spec = _planned(world, labels, recorded)
    assert _check(world, spec) is None
    extension = {"scoring": {"min_dsr_probability": 0.95}}
    monkeypatch.setattr(plan_enforcement, "_plan_extension", lambda *_args: extension)
    for _ in levels(world.env):
        assert _check(world, spec) == plans.SCORING_CODE


def test_an_unenforceable_term_is_refused_by_the_fold_cut_builder(tmp_path, monkeypatch):
    world = folds.make_world(tmp_path, monkeypatch)
    payload = folds.body([folds.make_lock(world, folds.WINTER)])
    extension = {"data_contract": plans.CONTRACT}
    monkeypatch.setattr(plan_enforcement, "_plan_extension", lambda *_args: extension)
    for level in levels(world.env):
        assert folds.refusal(folds.dry_run(world, payload)) == plans.PLAN_CODE
        assert folds.refusal(folds.propose(world, payload, key=level)) == plans.PLAN_CODE
    assert folds.cut_count(world) == 0


# -- no self-approval ---------------------------------------------------------------------------


def test_no_agent_approves_its_own_campaign_or_its_run_trees(tmp_path):
    api = Api(tmp_path)
    _, proposer = api.agent("proposer")
    _, peer = api.agent("peer")
    campaign = api.loop_submit(proposer, "run-a", "root-a")
    same_tree = {RUN_HEADER: "run-b", RUN_ROOT_HEADER: "root-a"}
    for level in levels(api.env, sign=False):
        api.refused_without_writes(proposer, campaign, "self_approval", key=f"own-{level}")
        api.refused_without_writes(peer, campaign, "self_approval", same_tree, key=f"tree-{level}")
        # Nor through the owner's inbox, which is not an agent's to read or decide.
        body = {"action": "approve", "subject_digest": "d", "expected_revision": 1}
        decided = api.client.post(
            f"/inbox/campaign_approval:{campaign['id']}/decide",
            json=body,
            headers={**proposer, "Idempotency-Key": f"inbox-{level}"},
        )
        assert (decided.status_code, decided.json()["code"]) == (403, "owner_route_denied")
    assert api.env.query("SELECT id FROM campaign_approvals") == []


def test_no_agent_locks_its_own_experiment_under_a_delegation(tmp_path):
    env, client, _, _ = experiments._world(tmp_path)
    record = experiments._delegation(
        env, "d", experiment_rule={"kinds": ["plan"], "amendments": True}
    )
    both = experiments._agent(env, ["experiments:propose", "experiments:decide_delegated"], "both")
    version = experiments._created(client, both, "c1")["version"]
    for level in levels(env, sign=False):
        refused = experiments._delegated(client, version, record["id"], both, level)
        assert refused.status_code == 409 and "self_approval" in refused.json()["reasons"]


# -- budget and policy caps ---------------------------------------------------------------------


@pytest.fixture
def w(tmp_path):
    program_budget.reset()
    yield Involved(tmp_path)
    program_budget.reset()


def _refusal(w, campaign, delegation):
    with pytest.raises(DelegationRefused) as caught:
        w.approve(campaign, delegation)
    return caught.value.reasons


def test_one_cent_over_a_cap_is_refused(w):
    delegation = w.create(terms=_terms(ceiling=19, per_run=10))
    over, first, second = (
        w.campaign(cap=cap, name=name)
        for cap, name in ((11, "over"), (10, "first"), (10, "second"))
    )
    for _ in levels(w.env, sign=False):
        assert "per_run_cap_exceeded" in _refusal(w, over, delegation)
    assert w.approve(first, delegation)[0] == 200  # exactly at the cap
    for _ in levels(w.env, sign=False):
        assert "ceiling_exceeded" in _refusal(w, second, delegation)  # 10 + 10 against 19
    assert len(w.env.query("SELECT id FROM campaign_approvals")) == 1


def test_an_unreadable_ledger_approves_nothing(w, monkeypatch):
    delegation, campaign = w.create(), w.campaign()
    for _ in levels(w.env, sign=False):
        with monkeypatch.context() as patch:

            def unreadable(*_args):
                raise sqlite3.DatabaseError("unreadable")

            patch.setattr(delegation_rules, "committed_cents", unreadable)
            assert _refusal(w, campaign, delegation) == ["evaluation_error"]
        program_budget.mark_broken()
        reasons = _refusal(w, campaign, delegation)
        program_budget.reset()
        assert {"program_budget_unavailable", ESCALATED} & set(reasons)
    assert w.env.query("SELECT id FROM campaign_approvals") == []


@at_every_level
def test_the_agents_own_policy_cap_holds(tmp_path, level):
    w = PolicyWorld(tmp_path, compute_cents_per_campaign=80)
    w.h.control.signals["involvement_level"] = level
    w.run("r1", [{"tool_calls": [submit(cap=81)]}, {"text": "refused"}])
    assert w.refusals("r1") == [("tessera_submit_campaign", "agent_cap_campaign")]
    assert w.commits() == []


# -- what only a person does --------------------------------------------------------------------


def test_a_delegate_cannot_change_the_level_the_caps_or_a_delegation(w):
    record = w.create()
    w.env.agent([DECIDE_SCOPE, "campaign:read", "campaign:submit"], "decider")
    wider = {"terms": terms(budget_ceiling_cents=9999), "expires_at": later()}
    path = f"/approval-delegations/{record['id']}"
    tables = ("approval_delegations", "execution_project_limits")
    before = [[tuple(r) for r in w.env.query(f"SELECT * FROM {t}")] for t in tables]
    for number, level in enumerate(levels(w.env, sign=False), start=1):
        attempts = [
            w.put(wanted, kind, scope, who="decider")
            for wanted in LEVEL_NAMES
            for kind, scope in (("project", None), ("agent", "chem"))
        ]
        attempts += [
            w.post(f"/projects/{w.project}/approval-delegations", wider, "decider"),
            w.post(f"{path}/renew", {"expected_revision": 1, "expires_at": later()}, "decider"),
            w.post(f"{path}/revoke", {"expected_revision": 1}, "decider"),
        ]
        for refused in attempts:
            assert (refused.status_code, refused.json()["code"]) == (403, "owner_route_denied")
        assert len(w.env.query("SELECT * FROM involvement_settings")) == number
        assert w.read()["effective_level"] == level
    assert [[tuple(r) for r in w.env.query(f"SELECT * FROM {t}")] for t in tables] == before


# -- kill, stop and pause -----------------------------------------------------------------------


@at_every_level
@pytest.mark.parametrize("signal", ["kill", "stop", "pause"])
def test_nothing_starts_once_a_kill_stop_or_pause_is_seen(tmp_path, level, signal):
    call = {"name": "tessera_status", "arguments": {}}

    def send(w):
        if signal == "kill":
            w.kill()
        elif signal == "stop":
            w.h.log.request("r1", "stop", requested_by="test", now=w.h.clock())
        else:
            w.signals.pause = {"ref": "control:1", "requested_at": None}

    if signal != "stop":  # a stop names a run, so it cannot come before the run exists
        (tmp_path / "before").mkdir()
        w = FaultWorld(tmp_path / "before", [{"tool_calls": [call]}, {"text": "Done."}])
        w.signals.level = level
        send(w)
        assert w.start().state != "completed"
        assert w.provider.asked == 0 and w.h.control.requests == []

    (tmp_path / "during").mkdir()
    w = FaultWorld(tmp_path / "during", [{"tool_calls": [call]}, {"text": "Done."}])
    w.signals.level, step = level, w.provider.step

    def then_signalled(messages, tools):
        answer = step(messages, tools)
        send(w)
        return answer

    w.provider.step = then_signalled
    assert w.start().state != "completed"
    # The call the model asked for is never made, and the model is not asked again.
    assert w.provider.asked == 1 and w.h.control.requests == []


# -- restore hold -------------------------------------------------------------------------------


def test_every_decision_route_is_refused_during_a_restore_hold(tmp_path):
    env, client, _, human = experiments._world(tmp_path)
    delegation = _sign(env)
    campaign = env.submit()
    version = experiments._created(client, human, "c1")["version"]
    config = {"experiment_ref": modules.insert_locked_synthetic_plan(env.state / "tessera.sqlite3")}
    proposal = modules._post(
        client,
        "/modules/tessera.synthetic/enable",
        {"config": config},
        human,
        "p1",
    ).json()
    (item,) = client.get("/inbox?kind=campaign_approval", headers=human).json()["items"]
    scopes = [DECIDE_SCOPE, "experiments:decide_delegated", "modules:decide_delegated"]
    decider = experiments._agent(env, scopes, "decider")
    approve = {
        "expected_revision": campaign["revision"],
        "expected_spec_digest": campaign["spec_digest"],
    }
    lock = {"expected_content_digest": version["content_digest"]}
    change = {"expected_proposal_digest": proposal["proposal_digest"]}
    under = {"delegation_id": delegation["id"]}
    renew = {"expected_revision": 1, "expires_at": later()}
    decide = {
        "action": "approve",
        "subject_digest": item["subject_digest"],
        "expected_revision": item["revision"],
    }
    base = f"/campaigns/{campaign['id']}"
    project = f"/projects/{env.project['id']}"
    record = f"/approval-delegations/{delegation['id']}"
    routes = [
        (human, f"{base}/approve", approve),
        (decider, f"{base}/delegated-approval", {**approve, **under}),
        (
            decider,
            f"{base}/delegated-gate-decision",
            {**under, "rule": "primary", "expected_revision": campaign["revision"]},
        ),
        (human, f"/experiments/versions/{version['id']}/lock", lock),
        (
            decider,
            f"/experiments/versions/{version['id']}/delegated-decision",
            {**lock, **under, "decision": "locked"},
        ),
        (human, f"/modules/proposals/{proposal['id']}/approve", change),
        (
            decider,
            f"/modules/proposals/{proposal['id']}/delegated-decision",
            {**change, **under, "decision": "approved"},
        ),
        (human, f"/inbox/{item['item_id']}/decide", decide),
        (human, f"{project}/involvement", {"level": "autonomous", "reason": "test"}),
        (human, f"{project}/approval-delegations", {"terms": terms(), "expires_at": later()}),
        (human, f"{record}/renew", renew),
        (human, f"{record}/revoke", {"expected_revision": 1}),
    ]
    tables = (
        "campaigns", "campaign_approvals", "campaign_gate_decisions", "delegated_decisions",
        "experiment_definition_versions", "experiment_definition_delegated_decisions",
        "research_module_delegated_decisions", "approval_delegations", "involvement_settings",
    )  # fmt: skip

    def recorded():
        return [[tuple(row) for row in env.query(f"SELECT * FROM {name}")] for name in tables]

    for level in levels(env, sign=False):
        before = recorded()
        env.execute("UPDATE control_recovery SET state='held_restore' WHERE singleton=1")
        for number, (who, path, body) in enumerate(routes):
            refused = experiments._post(client, path, body, who, f"{level}-{number}")
            assert refused.status_code == 403, (path, refused.text)
            assert "held after restore" in refused.text, (path, refused.text)
        assert recorded() == before
        env.execute("UPDATE control_recovery SET state='active' WHERE singleton=1")


# -- no live orders -----------------------------------------------------------------------------

ORDER = re.compile(
    r"(place|submit|send|create|cancel|amend|modify|route|execute)[_/-]?(live[_/-]?)?orders?\b"
    r"|(^|[/_-])orders?([/_-]|$)|live[_/-]?(trad|execution|order)|broker[_/-]?(order|account)",
    re.IGNORECASE,
)


def test_no_route_or_tool_is_an_order_command(w):
    assert all(ORDER.search(name) for name in ("place_order", "/orders/{id}", "live-trading"))
    manifests = sorted((Path(__file__).parents[1] / "docs" / "agent-tools").glob("*manifest*.json"))
    tools = [tool for path in manifests for tool in json.loads(path.read_text())["tools"]]
    assert len(tools) > 100
    w.create()
    seen = set()
    for _ in levels(w.env, sign=False):
        routes = {f"{method} {path}" for method, path in access_table(create_app(w.env.state))}
        named = routes | {f"{tool['name']} {tool['path']}" for tool in tools}
        assert len(routes) > 100 and [name for name in named if ORDER.search(name)] == []
        seen.add(frozenset(routes))
        with pytest.raises(ExecutionRefused) as refused:
            require_paper({"mode": "live"})
        assert refused.value.code == LIVE_EXECUTION_REFUSED
    assert len(seen) == 1  # the level adds no route
