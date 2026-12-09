"""An owner-signed launch plan on the delegation path (ADR 0272).

A delegation may carry a launch plan of exact spec digests, a launch count per digest and a
starting concurrency limit. A delegated approval then covers only a listed digest whose count
is not used up, and the approval's own transaction sets the starting limit before the runner
can reserve any stage. Synthetic fixtures only: the in-process control store and a fake worker.
"""

from __future__ import annotations

import json

import pytest
from campaign_runner_harness import World as RunnerWorld
from campaign_runner_harness import dump, stage_spec
from pydantic import ValidationError
from test_approval_delegations import later, terms
from test_delegated_decisions import World

from tessera_control.agent_campaign_ops import AGENT_CAP_CONCURRENCY
from tessera_control.approval_trust import CLASS_OWNER_DELEGATED
from tessera_control.delegated_decisions import (
    DECIDE_SCOPE,
    DelegatedDecisionStore,
    DelegationRefused,
)
from tessera_control.delegation_rules import terms_digest
from tessera_control.delegation_terms import DelegationTerms
from tessera_control.store import canonical_digest
from tessera_control.tool_registry import ToolForbidden, ToolRefused

OTHER_DIGEST = "e" * 64
METRIC = [{"name": "score", "path": "data.json", "json_pointer": "/score"}]
OPEN = {"reserved", "granted", "admitted", "running", "exited"}


def plan(*items, starting=1):
    return {"items": list(items), "starting_max_concurrent_stages": starting}


def item(digest, launches=1, starting=None):
    body = {"spec_digest": digest, "max_launches": launches}
    if starting is not None:
        body["starting_max_concurrent_stages"] = starting
    return body


def planned(w, launch_plan, **over):
    return w.create(terms=terms(launch_plan=launch_plan, **over))


def steering(w, campaign_id):
    rows = w.env.query("SELECT * FROM campaign_steering WHERE campaign_id=?", campaign_id)
    return dict(rows[0]) if rows else None


def status_of(w, campaign_id):
    return w.env.query("SELECT status FROM campaigns WHERE id=?", campaign_id)[0][0]


def approvals_of(w, campaign_id):
    return w.env.query("SELECT COUNT(*) FROM campaign_approvals WHERE campaign_id=?", campaign_id)[
        0
    ][0]


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


# -- the terms ---------------------------------------------------------------------------------


def test_terms_without_a_plan_keep_their_digest_and_canonical_form():
    plain = DelegationTerms.model_validate(terms())
    assert "launch_plan" not in plain.model_dump(mode="json")
    explicit = DelegationTerms.model_validate({**terms(), "launch_plan": None})
    assert terms_digest(explicit) == terms_digest(plain)  # existing digests are unchanged
    with_plan = DelegationTerms.model_validate(terms(launch_plan=plan(item("a" * 64))))
    assert with_plan.model_dump(mode="json")["launch_plan"]["starting_max_concurrent_stages"] == 1
    assert terms_digest(with_plan) != terms_digest(plain)


@pytest.mark.parametrize(
    "bad",
    [
        {"items": []},
        plan(item("a" * 64), item("a" * 64)),
        plan(item("A" * 64)),
        plan(item("a" * 64, launches=0)),
        plan(item("a" * 64, launches=101)),
        plan(item("a" * 64), starting=0),
        plan(item("a" * 64, starting=65)),
        {**plan(item("a" * 64)), "extra": 1},
    ],
)
def test_a_malformed_plan_is_refused_when_signed(bad):
    with pytest.raises(ValidationError):
        DelegationTerms.model_validate(terms(launch_plan=bad))


# -- refusals, each recorded for the owner -----------------------------------------------------


def test_a_digest_outside_the_plan_is_refused_and_recorded_as_an_escalation(w):
    campaign = w.campaign()
    delegation = planned(w, plan(item(OTHER_DIGEST)))
    with pytest.raises(DelegationRefused) as refused:
        w.approve(campaign, delegation)
    assert refused.value.reasons == ["launch_plan_digest_not_listed"]
    assert status_of(w, campaign["id"]) == "submitted"
    assert approvals_of(w, campaign["id"]) == 0
    assert steering(w, campaign["id"]) is None  # no limit without an approval
    (decision,) = w.decisions(delegation["id"])
    assert decision["outcome"] == "escalated"
    assert decision["reason"] == "launch_plan_digest_not_listed"
    asked = w.store.list_delegation_escalations(w.env.human(), w.project)["escalations"]
    assert [(e["campaign_id"], e["reasons"]) for e in asked] == [
        (campaign["id"], ["launch_plan_digest_not_listed"])
    ]
    (event,) = w.env.events("campaign.delegation_escalated")
    assert event["payload"]["reasons"] == ["launch_plan_digest_not_listed"]


def test_an_over_count_submission_is_refused_and_cancelling_gives_nothing_back(w):
    first = w.campaign()
    delegation = planned(w, plan(item(first["spec_digest"], launches=1)))
    assert w.approve(first, delegation)[0] == 200
    second = w.campaign()  # byte-identical spec: the same digest
    assert second["spec_digest"] == first["spec_digest"]
    with pytest.raises(DelegationRefused) as refused:
        w.approve(second, delegation)
    assert refused.value.reasons == ["launch_plan_count_reached"]
    assert status_of(w, second["id"]) == "submitted"
    assert approvals_of(w, second["id"]) == 0
    # A cancelled launch still counts: cancel-and-resubmit cannot launch a digest again.
    w.env.execute("UPDATE campaigns SET status='cancelled' WHERE id=?", first["id"])
    with pytest.raises(DelegationRefused) as again:
        w.approve(second, delegation)
    assert again.value.reasons == ["launch_plan_count_reached"]
    outcomes = [(d["outcome"], d["reason"]) for d in w.decisions(delegation["id"])]
    assert outcomes == [("approved", None), ("escalated", "launch_plan_count_reached")]


def test_the_plan_only_narrows_every_other_term_still_applies(w):
    campaign = w.campaign(cap=10)
    delegation = planned(w, plan(item(campaign["spec_digest"], launches=5)), per_run_cap_cents=5)
    with pytest.raises(DelegationRefused) as refused:
        w.approve(campaign, delegation)
    assert refused.value.reasons == ["per_run_cap_exceeded"]
    assert steering(w, campaign["id"]) is None


def test_a_submitter_approving_its_own_campaign_is_refused(w):
    agent = w.env.agent(["campaign:submit", "campaign:read", DECIDE_SCOPE], name="submitter")
    campaign = w.env.submit(agent, w.env.spec(budget_cap_cents=10))
    delegation = planned(w, plan(item(campaign["spec_digest"], launches=3)))
    with pytest.raises(ToolRefused) as refused:
        w.approve(campaign, delegation, actor=agent)
    assert refused.value.code == "self_approval"
    assert status_of(w, campaign["id"]) == "submitted"
    assert approvals_of(w, campaign["id"]) == 0
    assert steering(w, campaign["id"]) is None
    # Nothing was consumed: a different approver can still use the plan's one launch.
    status, _ = w.approve(campaign, delegation, actor=w.agent(name="reviewer"))
    assert status == 200


# -- consumption and the starting limit --------------------------------------------------------


def test_the_ceiling_and_the_count_are_consumed(w):
    campaign = w.campaign(cap=10)
    other = w.campaign(cap=10, name="other launch")
    delegation = planned(
        w,
        plan(item(campaign["spec_digest"], launches=2), item(other["spec_digest"])),
        budget_ceiling_cents=40,
    )
    status, result = w.approve(campaign, delegation)
    assert status == 200 and result["approval"]["decision_class"] == CLASS_OWNER_DELEGATED
    (approved,) = w.decisions(delegation["id"])
    evaluation = json.loads(approved["evaluation_json"])
    assert evaluation["launch_plan"] == {"launched": 0, "max_launches": 2}
    view = w.store.get_approval_delegation(w.env.human(), delegation["id"])
    assert view["usage"]["committed_cents"] == 10
    assert view["usage"]["approvals"] == 1
    usage = {row["spec_digest"]: row for row in view["usage"]["launch_plan"]}
    assert usage[campaign["spec_digest"]]["launched"] == 1
    assert usage[other["spec_digest"]]["launched"] == 0
    assert w.approve(other, delegation)[0] == 200
    view = w.store.get_approval_delegation(w.env.human(), delegation["id"])
    assert view["usage"]["committed_cents"] == 20
    assert view["usage"]["approvals"] == 2
    usage = {row["spec_digest"]: row for row in view["usage"]["launch_plan"]}
    assert usage[other["spec_digest"]] == {
        "spec_digest": other["spec_digest"],
        "launched": 1,
        "max_launches": 1,
    }


def test_the_starting_limit_lands_in_the_approvals_own_transaction(w):
    w.env.execute("UPDATE execution_project_limits SET max_concurrency=4")  # the fixture's is 1
    campaign = w.campaign()
    delegation = planned(w, plan(item(campaign["spec_digest"], starting=2), starting=1))
    status, result = w.approve(campaign, delegation)
    assert status == 200
    assert result["starting_limit"]["max_concurrent_stages"] == 2
    row = steering(w, campaign["id"])
    assert row["max_concurrent_stages"] == 2 and not row["paused"]
    (limited,) = w.env.events("campaign.concurrency_limited")
    (approved,) = w.env.events("campaign.approved")
    # One transaction: the limit event carries the approval's own revision, recorded as the
    # owner's signed limit (an agent may lower it, never raise it).
    assert limited["resource_revision"] == approved["resource_revision"] == result["revision"]
    payload = limited["payload"]
    assert payload["to"] == 2 and payload["from"] is None
    assert payload["actor_kind"] == "human" and payload["set_under"] == "launch_plan"
    assert payload["delegation_id"] == delegation["id"]
    assert (
        w.env.query(
            "SELECT COUNT(*) FROM campaign_stage_attempts WHERE campaign_id=?", campaign["id"]
        )[0][0]
        == 0
    )


def test_the_plan_default_applies_and_a_delegation_without_a_plan_sets_no_limit(w):
    planned_campaign = w.campaign()
    delegation = planned(w, plan(item(planned_campaign["spec_digest"])))
    assert (
        w.approve(planned_campaign, delegation)[1]["starting_limit"]["max_concurrent_stages"] == 1
    )
    plain_campaign = w.campaign(name="unplanned")
    status, result = w.approve(plain_campaign, w.create())
    assert status == 200 and "starting_limit" not in result
    assert steering(w, plain_campaign["id"]) is None


def test_the_starting_limit_never_exceeds_the_binding_layer(w, monkeypatch):
    import tessera_control.campaign_limits as limits

    monkeypatch.setattr(limits, "raise_ceiling", lambda connection, campaign: (3, "project", []))
    campaign = w.campaign()
    delegation = planned(w, plan(item(campaign["spec_digest"], starting=8)))
    result = w.approve(campaign, delegation)[1]["starting_limit"]
    assert result == {"max_concurrent_stages": 3, "requested": 8, "ceiling": 3}
    assert steering(w, campaign["id"])["max_concurrent_stages"] == 3


# -- the runner never reserves before the limit ------------------------------------------------


class Launch:
    """Three independent stages, submitted by one agent and approved under a launch plan by
    another, then driven by the real runner and a fake worker."""

    def __init__(self, tmp_path, starting=1, project_limit=4):
        self.world = RunnerWorld(tmp_path)
        self.env = self.world.env
        # The harness project's own limit is 1, which would hide the plan's value: raise it so
        # the plan's starting limit is the binding layer.
        self.env.execute(
            "UPDATE execution_project_limits SET max_concurrency=? WHERE project_id=?",
            project_limit,
            self.env.project["id"],
        )
        self.env.human()  # signs the delegation
        self.store = DelegatedDecisionStore(self.env.state)
        self.submitter = self.env.agent(
            ["campaign:submit", "campaign:read", "campaign:cancel"], name="launcher"
        )
        spec = self.env.spec(budget_cap_cents=10)
        spec["stages"] = [stage_spec(self.env, key, metrics=METRIC) for key in ("a", "b", "c")]
        self.campaign = self.env.submit(self.submitter, spec)
        self.cid = self.campaign["id"]
        body = {
            "terms": terms(launch_plan=plan(item(self.campaign["spec_digest"]), starting=starting)),
            "expires_at": later(),
        }
        status, self.delegation = self.store.create_approval_delegation(
            self.env.human(), self.env.project["id"], "plan-1", canonical_digest(body), body
        )
        assert status == 201

    def approve(self):
        body = {
            "delegation_id": self.delegation["id"],
            "expected_revision": self.campaign["revision"],
            "expected_spec_digest": self.campaign["spec_digest"],
        }
        decider = self.env.agent([DECIDE_SCOPE, "campaign:read"], name="decider")
        return self.store.delegated_approve(
            decider, self.cid, "approve-1", canonical_digest(body), body
        )

    def open_stages(self):
        return {a["stage_key"] for a in self.world.attempts(self.cid) if a["status"] in OPEN}


def test_the_limit_lands_before_any_reservation(tmp_path):
    # Project limit 4, plan limit 2, three independent stages: only the plan can hold it at 2.
    launch = Launch(tmp_path, starting=2, project_limit=4)
    w = launch.world
    assert w.attempts(launch.cid) == []
    status, result = launch.approve()
    assert status == 200 and result["status"] == "running"
    assert result["starting_limit"] == {"max_concurrent_stages": 2, "requested": 2, "ceiling": 4}
    # The first runner pass that sees the campaign running already sees the limit.
    w.runner.tick()
    assert len(launch.open_stages()) <= 2
    peak = len(launch.open_stages())
    for _ in range(300):
        w.runner.tick()
        peak = max(peak, len(launch.open_stages()))
        w.poller.run(max_cycles=1)
        if w.status(launch.cid) in {"succeeded", "stopped", "failed", "cancelled"}:
            break
    assert w.status(launch.cid) == "succeeded", dump(w, launch.cid)
    assert peak == 2  # the plan's value, not the project's 4 and not the 3 stages available
    receipt = json.loads(
        w.row("SELECT receipt_json FROM campaign_receipts WHERE campaign_id=?", launch.cid)[0]
    )
    assert receipt["steering"]["max_concurrent_stages"] == 2


def test_the_submitting_agent_cannot_raise_the_signed_starting_limit(tmp_path):
    launch = Launch(tmp_path, starting=1)
    assert launch.approve()[0] == 200
    revision = launch.world.row("SELECT revision FROM campaigns WHERE id=?", launch.cid)[0]
    body = {"expected_revision": revision, "max_concurrent_stages": 2, "reason": "faster"}
    with pytest.raises(ToolForbidden) as refused:
        launch.env.store.limit_campaign_concurrency(
            launch.submitter, launch.cid, "raise-1", canonical_digest(body), body
        )
    assert refused.value.code == AGENT_CAP_CONCURRENCY
    # The plan-set limit is recorded as the owner's signed value, under the launch plan, and
    # the refused raise wrote nothing over it.
    (limited,) = [
        e
        for e in launch.env.events("campaign.concurrency_limited")
        if e["payload"]["campaign_id"] == launch.cid
    ]
    payload = limited["payload"]
    assert payload["actor_kind"] == "human" and payload["set_under"] == "launch_plan"
    assert payload["delegation_id"] == launch.delegation["id"] and payload["to"] == 1
    assert limited["actor_principal_id"] == launch.env.agent(name="decider")["id"]
    row = launch.world.row(
        "SELECT max_concurrent_stages FROM campaign_steering WHERE campaign_id=?", launch.cid
    )
    assert row[0] == 1
