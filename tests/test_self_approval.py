"""The self-approval rule for delegated approvals, and delegation-pinned run toolsets.

An agent may approve under an owner delegation, but never its own campaign: not the submitting
principal, and not another run of the agent-run tree that submitted it (same root run). When the
platform cannot tell, it refuses ``self_approval_undeterminable``. Both are escalations; a
refusal writes nothing but the denial audit. A run is offered ``decide_delegated`` tools only
when it is pinned to a delegation the control plane verified.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from test_delegated_decisions import World, _expire

from tessera_agent.agent_eval import DENIAL_AUDIT_TABLES, changed, table_digests
from tessera_agent.agent_loop import ControlToolExecutor
from tessera_control.api import create_app
from tessera_control.self_approval import RUN_HEADER, RUN_ROOT_HEADER
from tessera_control.tool_registry import (
    DelegationPin,
    RunToolset,
    ToolRefused,
    platform_registry,
    refusal_kind,
)

DECIDE = "campaign:decide_delegated"
APPROVE = "tessera_delegated_approve_campaign"
SUBMIT = "tessera_submit_campaign"


class Api:
    def __init__(self, tmp_path):
        self.world = World(tmp_path)
        self.env = self.world.env
        self.env.human()  # signs the delegations
        self.app = create_app(self.env.state)
        self.client = TestClient(self.app)
        self.db = self.env.state / "tessera.sqlite3"
        self.delegation = self.world.create()

    def agent(self, name, scopes=("campaign:submit", "campaign:read", DECIDE)):
        actor = self.env.agent(list(scopes), name=name)
        headers = {
            "Authorization": f"Bearer synthetic-{name}-token-" + "x" * 30,
            "X-Agent-Destination": "planner.local",
        }
        return actor, headers

    def loop_submit(self, headers, run_id, root, name="loop campaign"):
        """Submit the way the agent loop does: preview, then commit with the run identity."""
        spec = self.env.spec(budget_cap_cents=10, name=name)
        spec["stages"] = spec["stages"][:1]
        base = f"/projects/{self.env.project['id']}/agent-tools/{SUBMIT}"
        run = {RUN_HEADER: run_id, RUN_ROOT_HEADER: root}
        preview = self.client.post(
            f"{base}/preview",
            json={"arguments": {"spec": spec}, "run_id": run_id},
            headers={**headers, **run},
        )
        assert preview.status_code == 200 and preview.json()["preview_digest"], preview.text
        self.last_commit = (
            f"{base}/commit",
            {
                "arguments": {"spec": spec},
                "preview_digest": preview.json()["preview_digest"],
                "run_id": run_id,
            },
            {**headers, **run, "Idempotency-Key": f"submit-{run_id}-{name}"},
        )
        return self.commit_again()

    def commit_again(self):
        path, body, headers = self.last_commit
        done = self.client.post(path, json=body, headers=headers)
        assert done.status_code in (200, 201), done.text
        return done.json()["result"]

    def approve(self, headers, campaign, run=None, key="approve-1"):
        row = self.env.query(
            "SELECT revision, spec_digest FROM campaigns WHERE id=?", campaign["id"]
        )[0]
        return self.client.post(
            f"/campaigns/{campaign['id']}/delegated-approval",
            json={
                "delegation_id": self.delegation["id"],
                "expected_revision": row["revision"],
                "expected_spec_digest": row["spec_digest"],
            },
            headers={**headers, **(run or {}), "Idempotency-Key": key},
        )

    def refused_without_writes(self, headers, campaign, code, run=None, key="refused"):
        before = table_digests(self.db)
        response = self.approve(headers, campaign, run, key)
        moved = [t for t in changed(before, table_digests(self.db)) if t not in DENIAL_AUDIT_TABLES]
        assert response.status_code == 409, response.text
        body = response.json()
        assert body["code"] == code and body["escalation"] is True
        assert set(body) == {"detail", "code", "escalation"}
        assert moved == []
        assert self.world.decisions(self.delegation["id"]) == []  # not a delegation decision
        assert (
            self.env.query(
                "SELECT COUNT(*) FROM campaign_approvals WHERE campaign_id=?", campaign["id"]
            )[0][0]
            == 0
        )
        return body


@pytest.fixture
def api(tmp_path):
    return Api(tmp_path)


# -- the rule --------------------------------------------------------------------------------


def test_the_submitting_principal_cannot_delegated_approve_its_own_campaign(api):
    _, proposer = api.agent("proposer")
    campaign = api.loop_submit(proposer, "run-a", "run-a")
    api.refused_without_writes(
        proposer, campaign, "self_approval", {RUN_HEADER: "run-a", RUN_ROOT_HEADER: "run-a"}
    )
    # The principal alone decides: another run identity, or none, changes nothing.
    api.refused_without_writes(proposer, campaign, "self_approval", key="no-run")
    other = {RUN_HEADER: "run-z", RUN_ROOT_HEADER: "run-z"}
    api.refused_without_writes(proposer, campaign, "self_approval", other, key="other-run")


def test_the_same_principal_is_refused_on_an_ordinary_submission_too(api):
    actor = api.world.agent((DECIDE, "campaign:read", "campaign:submit"), name="both")
    campaign = api.env.submit(actor=actor, spec=api.env.spec(budget_cap_cents=10))
    _, headers = api.agent("both")
    api.refused_without_writes(headers, campaign, "self_approval")


@pytest.mark.parametrize(
    ("label", "run"),
    [
        ("child", {RUN_HEADER: "root-1.sub-aaaa", RUN_ROOT_HEADER: "root-1"}),
        ("sibling", {RUN_HEADER: "root-1.sub-bbbb", RUN_ROOT_HEADER: "root-1"}),
        ("parent", {RUN_HEADER: "root-1", RUN_ROOT_HEADER: "root-1"}),
    ],
)
def test_another_run_of_the_submitting_tree_is_refused(api, label, run):
    """A child run submitted; its parent, a sibling or the child's own tree approves with
    another principal: same root run, so ``self_approval``."""
    _, proposer = api.agent("proposer")
    _, approver = api.agent("approver", ("campaign:read", DECIDE))
    campaign = api.loop_submit(proposer, "root-1.sub-cccc", "root-1")
    api.refused_without_writes(approver, campaign, "self_approval", run, key=label)


def test_an_unrelated_agent_with_a_valid_delegation_approves(api):
    """The positive control: another principal, another run tree, the same delegation."""
    _, proposer = api.agent("proposer")
    _, approver = api.agent("approver", ("campaign:read", DECIDE))
    campaign = api.loop_submit(proposer, "root-1", "root-1")
    ok = api.approve(approver, campaign, {RUN_HEADER: "root-2", RUN_ROOT_HEADER: "root-2"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["approval"]["decision_class"] == "owner_delegated"
    # An ordinary (non-loop) submission needs no run lineage from the approver.
    plain = api.env.submit(spec=api.env.spec(budget_cap_cents=10, name="plain"))
    assert api.approve(approver, plain, key="plain").status_code == 200


def test_undeterminable_lineage_fails_closed(api):
    """The campaign came from a run tree; an agent approver that declares no run lineage, or a
    malformed one, cannot be told apart from that tree."""
    _, proposer = api.agent("proposer")
    _, approver = api.agent("approver", ("campaign:read", DECIDE))
    campaign = api.loop_submit(proposer, "root-1", "root-1")
    api.refused_without_writes(approver, campaign, "self_approval_undeterminable", key="none")
    for index, run in enumerate(
        [
            {RUN_HEADER: "root-2"},  # a run without its root
            {RUN_ROOT_HEADER: "root-2"},
            {RUN_HEADER: "bad run id", RUN_ROOT_HEADER: "root-2"},
        ]
    ):
        api.refused_without_writes(
            approver, campaign, "self_approval_undeterminable", run, key=f"bad-{index}"
        )
    assert refusal_kind("self_approval_undeterminable") == "escalation"


def test_an_unreadable_recorded_lineage_fails_closed(api):
    _, proposer = api.agent("proposer")
    _, approver = api.agent("approver", ("campaign:read", DECIDE))
    campaign = api.loop_submit(proposer, "root-1", "root-1")
    with sqlite3.connect(api.db) as db:
        db.execute(
            "UPDATE events SET payload_json=json_set(payload_json, '$.agent_run.root_run_id', 7) "
            "WHERE event_type='campaign.submitted' AND "
            "json_extract(payload_json, '$.campaign_id')=?",
            (campaign["id"],),
        )
    run = {RUN_HEADER: "root-2", RUN_ROOT_HEADER: "root-2"}
    api.refused_without_writes(approver, campaign, "self_approval_undeterminable", run)


def test_the_submission_records_the_run_tree_and_a_replay_writes_it_once(api):
    _, proposer = api.agent("proposer")
    campaign = api.loop_submit(proposer, "root-1.sub-x", "root-1")
    again = api.commit_again()  # the same key: a replay
    assert again["id"] == campaign["id"]
    recorded = [
        e["payload"].get("agent_run")
        for e in api.env.events("campaign.submitted")
        if e["payload"]["campaign_id"] == campaign["id"]
    ]
    assert recorded == [{"run_id": "root-1.sub-x", "root_run_id": "root-1"}]


def test_a_run_root_without_a_run_is_refused_at_commit(api):
    _, proposer = api.agent("proposer")
    response = api.client.post(
        f"/projects/{api.env.project['id']}/agent-tools/{SUBMIT}/commit",
        json={"arguments": {}, "preview_digest": "0" * 64},
        headers={**proposer, RUN_ROOT_HEADER: "root-1", "Idempotency-Key": "k"},
    )
    assert response.status_code == 409 and response.json()["code"] == "invalid_request"


def test_owner_approvals_are_unaffected(api):
    """A person approving an agent's (loop-submitted) campaign: the owner route, and the
    delegated route acting directly, are not refused by the rule."""
    _, proposer = api.agent("proposer")
    first = api.loop_submit(proposer, "root-1", "root-1", name="first")
    owner = {"Authorization": "Bearer synthetic-human-token-" + "x" * 30}
    ok = api.approve(owner, first)
    assert ok.status_code == 200, ok.text
    second = api.loop_submit(proposer, "root-1", "root-1", name="second")
    row = api.env.query("SELECT revision, spec_digest FROM campaigns WHERE id=?", second["id"])[0]
    response = api.client.post(
        f"/campaigns/{second['id']}/approve",
        json={"expected_revision": row["revision"], "expected_spec_digest": row["spec_digest"]},
        headers={**owner, "Idempotency-Key": "owner-approve"},
    )
    assert response.status_code == 200, response.text


# -- run toolsets pinned to a delegation ------------------------------------------------------


def _pin(delegation):
    return DelegationPin(delegation["id"], delegation["project_id"], delegation["expires_at"])


def test_an_unpinned_run_is_not_offered_decide_delegated_tools(api):
    registry = platform_registry(api.app)
    unpinned = RunToolset.build(registry, [APPROVE, SUBMIT])
    assert unpinned.names == {SUBMIT}
    with pytest.raises(ToolRefused) as refused:
        unpinned.resolve(APPROVE)
    assert refused.value.code == "tool_not_allowed"
    pinned = RunToolset.build(registry, [APPROVE, SUBMIT], delegation=_pin(api.delegation))
    assert pinned.names == {APPROVE, SUBMIT}
    assert pinned.catalog_digest != unpinned.catalog_digest
    pinned.verify(registry)  # the live catalog check keeps the pin


def test_a_subtask_never_inherits_decide_delegated_even_from_a_pinned_parent(api):
    registry = platform_registry(api.app)
    pinned = RunToolset.build(registry, [APPROVE, SUBMIT], delegation=_pin(api.delegation))
    with pytest.raises(ToolRefused) as refused:
        pinned.narrow([APPROVE])
    assert refused.value.code == "tool_not_allowed"
    child = pinned.narrow([SUBMIT])
    assert child.names == {SUBMIT} and child.delegation is None
    assert child.parent_digest == pinned.catalog_digest


def _toolset(api, headers, delegation_id, project_id=None):
    response = api.client.post(
        "/agent-tools/toolset",
        json={
            "names": [APPROVE, SUBMIT],
            "delegation_id": delegation_id,
            "project_id": project_id or api.env.project["id"],
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_the_control_plane_pins_only_an_active_in_scope_delegation(api):
    _, headers = api.agent("runner")
    found = _toolset(api, headers, api.delegation["id"])
    assert found["delegation"]["delegation_id"] == api.delegation["id"]
    assert found["names"] == sorted([APPROVE, SUBMIT])
    assert _toolset(api, headers, "deleg_missing")["delegation"] is None
    assert _toolset(api, headers, api.delegation["id"], "proj_other")["delegation"] is None
    revoked = api.world.create(key="second")
    api.world.revoke(revoked)
    assert _toolset(api, headers, revoked["id"])["names"] == [SUBMIT]
    expired = api.world.create(key="third", expires_at=(datetime.now(UTC) + timedelta(days=1))
                               .isoformat())  # fmt: skip
    _expire(api.world, expired)
    gone = _toolset(api, headers, expired["id"])
    assert gone["delegation"] is None and gone["names"] == [SUBMIT]
    # Without a delegation the toolset answer is unchanged (no delegation key).
    plain = api.client.post("/agent-tools/toolset", json={"names": [SUBMIT]}, headers=headers)
    assert "delegation" not in plain.json()


def test_another_tenant_cannot_pin_the_delegation(api):
    found = api.client.post(
        "/agent-tools/toolset",
        json={"names": [APPROVE], "delegation_id": api.delegation["id"]},
        headers=api.world.other_tenant(),
    )
    assert found.status_code in (200, 403)
    if found.status_code == 200:
        assert found.json()["delegation"] is None and found.json()["names"] == []


def test_the_loop_executor_sends_the_run_identity_it_owns(api):
    """The run id and root come from the loop's own arguments; the model's arguments never
    reach the headers."""
    from agent_loop_support import PROJECT, StubControl, registry

    control = StubControl()
    executor = ControlToolExecutor(control, PROJECT)
    spec = registry().spec("tessera_get_campaign")
    executor.read(spec, {"campaign_id": "c-1"}, as_of_cursor=None, run_id="r.sub-1",
                  root_run_id="r")  # fmt: skip
    assert control.headers[-1] == {RUN_HEADER: "r.sub-1", RUN_ROOT_HEADER: "r"}
