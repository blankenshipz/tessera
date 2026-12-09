"""ADR 0281 work package A: an agent's operations on its OWN campaigns, at both layers.

The host (``PolicyToolExecutor`` + ``agent_ops``) and the control plane
(``agent_campaign_ops`` inside the existing store commands) each refuse, with the same stable
codes: another principal's campaign, a missing or non-plain reason, more than six operations
per campaign per hour, a resume within five minutes of the agent's own pause, a raise of a
concurrency limit, and a stage retry that is not an infrastructure failure or exceeds the
stages' own retry budget. Every attempt on an own campaign is audited on its proposal and
rendered in plain words for the owner.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_agent_policy import AGENT, World, submit
from test_campaign_steering_controls import Steer

from tessera_agent.agent_loop import ToolOutcome
from tessera_agent.agent_ops import op_records, render_actions
from tessera_agent.agent_policy import PolicyToolExecutor
from tessera_control import agent_campaign_ops as agent_ops
from tessera_control.campaign_rerun import RerunCampaign
from tessera_control.store import Conflict, NotFound, StoreError, _connect, canonical_digest
from tessera_control.tool_registry import Refusal, ToolForbidden, ToolRefused

# -- the control plane -------------------------------------------------------------------------


def _stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _host(s: Steer, actor: dict) -> dict:
    """Make ``actor`` a loop agent: the principal that reported for a live agent's name."""
    s.env.execute(
        "INSERT INTO events (org_id, project_id, task_id, event_type, resource_revision, "
        "actor_principal_id, created_at, payload_json) VALUES (?,?,NULL,?,1,?,?,?)",
        actor["org_id"],
        s.env.project["id"],
        "agent.reported",
        actor["id"],
        _stamp(datetime.now(UTC)),
        json.dumps({"agent": "chem-researcher", "has_status": 1}),
    )
    return actor


def _call(s: Steer, method: str, *args, actor=None, **extra):
    s.n += 1
    body = {"expected_revision": s.revision(), "reason": "because", **extra}
    return getattr(s.env.store, method)(
        actor or s.agent, s.cid, *args, f"op-{s.n}", canonical_digest(body), body
    )


def _fake_ops(s: Steer, actor: dict, n: int, *, ago: int = 0, kind="campaign.paused"):
    for _ in range(n):
        s.env.execute(
            "INSERT INTO events (org_id, project_id, task_id, event_type, resource_revision, "
            "actor_principal_id, created_at, payload_json) VALUES (?,?,NULL,?,1,?,?,?)",
            actor["org_id"],
            s.env.project["id"],
            kind,
            actor["id"],
            _stamp(datetime.now(UTC) - timedelta(seconds=ago)),
            json.dumps({"campaign_id": s.cid}),
        )


def test_a_loop_agent_operates_only_on_campaigns_it_submitted(tmp_path):
    s = Steer(tmp_path, stages=("a", "b"))
    other = _host(s, s.env.agent(["campaign:read", "campaign:cancel"], "other-agent"))
    for method, args in (
        ("pause_campaign", ()),
        ("cancel_campaign", ()),
        ("cancel_campaign_stage", ("a",)),
        ("limit_campaign_concurrency", ()),
    ):
        extra = {"max_concurrent_stages": 1} if method.startswith("limit") else {}
        # Another agent's campaign is not even visible (audit O-05): the same NotFound as a
        # missing id, so no existence leaks; nothing is written.
        with pytest.raises((ToolForbidden, NotFound)) as refused:
            _call(s, method, *args, actor=other, **extra)
        assert getattr(refused.value, "code", "not_found") in {"not_own_campaign", "not_found"}
    # A person's campaign (a round-2 campaign is a person's) is never an agent's either.
    owner_campaign = s.env.approve(s.env.submit(None, s.env.spec()))
    mine = _host(s, s.agent)
    body = {"expected_revision": owner_campaign["revision"], "reason": "because"}
    with pytest.raises((ToolForbidden, NotFound)) as refused:
        s.env.store.pause_campaign(mine, owner_campaign["id"], "k", canonical_digest(body), body)
    assert getattr(refused.value, "code", "not_found") in {"not_own_campaign", "not_found"}
    # The server's own check, for a row the agent did read (defence in depth, ADR 0281).
    connection = _connect(s.env.state / "tessera.sqlite3")
    try:
        row = connection.execute(
            "SELECT * FROM campaigns WHERE id=?", (owner_campaign["id"],)
        ).fetchone()
        with pytest.raises(ToolForbidden) as refused:
            agent_ops.guard(connection, mine, row, "pause", "because")
        assert refused.value.code == "not_own_campaign"
    finally:
        connection.close()
    assert s.events("campaign.paused") == []


@pytest.mark.parametrize(
    "reason, ok",
    [
        ("three heartbeat give-ups in ten minutes", True),
        ("x" * 300, True),
        ("x" * 301, False),
        ("", False),
        ("line one\nline two", False),
        ("run `rm -rf /`", False),
        ("see $HOME", False),
        (" leading space", False),
    ],
)
def test_a_loop_agent_needs_a_plain_words_reason(tmp_path, reason, ok):
    s = Steer(tmp_path, stages=("a",))
    _host(s, s.agent)
    if ok:
        assert _call(s, "pause_campaign", reason=reason)[0] == 200
        assert s.events("campaign.paused")[0]["payload"]["reason"] == reason
    else:
        # An empty reason fails the body's own validation first (also a refusal, no write).
        with pytest.raises((ToolRefused, StoreError)) as refused:
            _call(s, "pause_campaign", reason=reason)
        assert getattr(refused.value, "code", "agent_ops_reason") == "agent_ops_reason"
        assert s.events("campaign.paused") == []


def test_at_most_six_operations_per_campaign_per_rolling_hour(tmp_path):
    s = Steer(tmp_path, stages=("a",))
    _host(s, s.agent)
    _fake_ops(s, s.agent, 6, ago=3601)  # older than an hour: not counted
    _fake_ops(s, s.agent, 5, ago=60)  # five in the hour: the sixth is allowed
    assert _call(s, "pause_campaign")[0] == 200
    with pytest.raises(ToolRefused) as refused:  # the seventh is not
        _call(s, "cancel_campaign")
    assert refused.value.code == "agent_ops_rate"
    # A person is never rate-guarded.
    assert _call(s, "cancel_campaign", actor=s.env.human())[0] == 200


@pytest.mark.parametrize("ago, ok", [(299, False), (301, True)])
def test_no_resume_within_five_minutes_of_the_agents_own_pause(tmp_path, ago, ok):
    s = Steer(tmp_path, stages=("a",))
    _host(s, s.agent)
    _call(s, "pause_campaign")
    s.env.execute(
        "UPDATE events SET created_at=? WHERE event_type='campaign.paused'",
        _stamp(datetime.now(UTC) - timedelta(seconds=ago)),
    )
    if ok:
        assert _call(s, "resume_campaign")[0] == 200
    else:
        with pytest.raises(ToolRefused) as refused:
            _call(s, "resume_campaign")
        assert refused.value.code == "agent_ops_too_soon"


def test_an_agent_not_hosting_a_live_agent_keeps_the_existing_rules(tmp_path):
    s = Steer(tmp_path, stages=("a",))
    # The steering agent never reported for a live agent's name: ADR 0061 rules only.
    _call(s, "pause_campaign", reason="multi\nline is fine for an external agent")
    assert _call(s, "resume_campaign")[0] == 200


def test_a_second_cancel_is_a_no_op_answer_for_an_agent(tmp_path):
    s = Steer(tmp_path, stages=("a", "b"))
    _host(s, s.agent)
    first = _call(s, "cancel_campaign_stage", "a")
    again = _call(s, "cancel_campaign_stage", "a")
    assert first[1]["cancel_requested"] and again == (
        200,
        {
            "campaign_id": s.cid,
            "stage_key": "a",
            "cancel_requested": True,
            "already_requested": True,
        },
    )
    assert len(s.events("campaign.stage_cancel_requested")) == 1
    _call(s, "cancel_campaign")
    status, body = _call(s, "cancel_campaign")
    assert status == 200 and body["status"] == "cancel_requested"
    s.env.execute("UPDATE campaigns SET status='cancelled' WHERE id=?", s.cid)
    status, body = _call(s, "cancel_campaign")
    assert status == 200 and body["already_finished"] is True
    assert len(s.events("campaign.cancel_requested")) == 1
    # A person still gets the existing conflict.
    with pytest.raises(Conflict, match="already finished"):
        _call(s, "cancel_campaign", actor=s.env.human())


def _finished(s: Steer, failure: dict[str, str | None], infra_retries=2):
    """Mark the campaign finished with one attempt per stage ending in ``failure[key]``."""
    spec = json.loads(s.world.row("SELECT spec_json FROM campaigns WHERE id=?", s.cid)["spec_json"])
    for stage in spec["stages"]:
        stage.setdefault("retry", {})["infra_retries"] = infra_retries
    s.env.execute(
        "UPDATE campaigns SET status='failed', spec_json=? WHERE id=?", json.dumps(spec), s.cid
    )
    for key, failure_class in failure.items():
        status = "succeeded" if failure_class == "ok" else "failed"
        s.env.execute(
            "UPDATE campaign_stages SET status=? WHERE campaign_id=? AND stage_key=?",
            status,
            s.cid,
            key,
        )
        s.env.execute(
            "UPDATE campaign_stage_attempts SET failure_class=? WHERE campaign_id=? "
            "AND stage_key=?",
            None if failure_class == "ok" else failure_class,
            s.cid,
            key,
        )


def _retry(s, actor, **body):
    request = RerunCampaign.model_validate(
        {"mode": "failed_stages", "budget_cap_cents": 10, "reason": "infra retry", **body}
    )
    connection = _connect(s.env.state / "tessera.sqlite3")
    try:
        campaign = connection.execute("SELECT * FROM campaigns WHERE id=?", (s.cid,)).fetchone()
        return agent_ops.check_retry(connection, actor, campaign, request)
    finally:
        connection.close()


def _attempted(s: Steer) -> None:
    """One recorded attempt per stage (test state only; the runner is not driven here)."""
    s.env.execute(
        "INSERT INTO campaign_stage_attempts (id, campaign_id, stage_key, attempt, status, "
        "hold_cents, revision, created_at, updated_at) SELECT 'att_' || stage_key, campaign_id, "
        "stage_key, 1, 'failed_permanent', 0, 1, '2026-12-05T00:00:00Z', '2026-12-05T00:00:00Z' "
        "FROM campaign_stages WHERE campaign_id=?",
        s.cid,
    )


@pytest.mark.parametrize(
    "failure, code",
    [
        ({"a": "infra_salad_reallocated"}, None),
        # A crash alone is no longer infrastructure: only the exit-1 identical-output rule.
        ({"a": "salad_container_exited_nonzero"}, "retry_exit1_identical"),
        ({"a": "provider_reallocated_before_custody"}, None),
        ({"a": "salad_not_passed"}, "agent_retry_not_infra"),  # a verdict, never retried
        ({"a": "task_failed"}, "agent_retry_not_infra"),
        ({"a": None}, "agent_retry_not_infra"),
    ],
)
def test_a_stage_retry_only_for_an_infrastructure_failure(tmp_path, failure, code):
    s = Steer(tmp_path, stages=("a",))
    _host(s, s.agent)
    _attempted(s)
    _finished(s, failure)
    if code is None:
        assert _retry(s, s.agent) is True
    else:
        with pytest.raises(ToolRefused) as refused:
            _retry(s, s.agent)
        assert refused.value.code == code


def test_a_stage_retry_needs_failed_stages_mode_a_cap_and_retry_budget(tmp_path):
    s = Steer(tmp_path, stages=("a",))
    _host(s, s.agent)
    _attempted(s)
    _finished(s, {"a": "infra_salad_reallocated"}, infra_retries=0)
    with pytest.raises(ToolRefused) as refused:
        _retry(s, s.agent)
    assert refused.value.code == "agent_retry_budget"  # the spec allows no infra retry
    for body in ({"mode": "identical", "budget_cap_cents": None}, {"budget_cap_cents": None}):
        with pytest.raises(ToolRefused) as refused:
            _retry(s, s.agent, **body)
        assert refused.value.code == "agent_retry_mode"
    with pytest.raises(ToolRefused) as refused:
        _retry(s, s.agent, reason=None)
    assert refused.value.code == "agent_ops_reason"
    other = _host(s, s.env.agent(["campaign:read", "campaign:submit"], "other-agent"))
    with pytest.raises(ToolForbidden):
        _retry(s, other)


# -- the agent host -----------------------------------------------------------------------------


class Inner:
    def __init__(self, answer=None):
        self.sent = []
        self.answer = answer

    def direct(self, spec, arguments, **kw):
        self.sent.append((spec.name, dict(arguments), kw.get("idempotency_key")))
        if isinstance(self.answer, Refusal):
            return ToolOutcome(refusal=self.answer)
        return ToolOutcome(output=self.answer or {"ok": True})


def _gate(tmp_path, answer=None, **policy):
    w = World(tmp_path, **policy)
    w.run("r1", [{"tool_calls": [submit()]}, {"text": "Submitted."}])
    inner = Inner(answer)
    return w, inner, PolicyToolExecutor(inner, w.budget)


def _op(gate, tool, campaign="cmp-1", key="k", **args):
    body = {"campaign_id": campaign, "expected_revision": 1, "reason": "too many give-ups", **args}
    return gate.direct(SimpleNamespace(name=tool), body, idempotency_key=key, run_id="r2")


def _records(w):
    (proposal,) = [p for p in w.budget.proposals.list(agent=AGENT) if p["campaign_id"] == "cmp-1"]
    return op_records(proposal)


def test_host_refuses_another_campaign_before_the_control_plane(tmp_path):
    w, inner, gate = _gate(tmp_path)
    for tool in ("tessera_pause_campaign", "tessera_cancel_campaign", "tessera_rerun_campaign"):
        assert _op(gate, tool, campaign="cmp-9").refusal.code == "not_own_campaign"
    assert inner.sent == []


@pytest.mark.parametrize(
    "args, key, code",
    [
        ({"reason": "bad\nreason"}, "k", "agent_ops_reason"),
        ({"reason": None}, "k", "agent_ops_reason"),
        ({}, None, "agent_ops_key"),
    ],
)
def test_host_needs_a_reason_and_a_key_and_audits_the_refusal(tmp_path, args, key, code):
    w, inner, gate = _gate(tmp_path)
    assert _op(gate, "tessera_pause_campaign", key=key, **args).refusal.code == code
    assert inner.sent == []
    (record,) = _records(w)
    assert (record["action"], record["outcome"], record["code"]) == ("pause", "refused", code)
    assert record["run_id"] == "r2" and record["agent"] == AGENT


def test_host_rate_guard_and_too_soon_resume(tmp_path):
    w, inner, gate = _gate(tmp_path)
    start = w.h.clock.now
    assert _op(gate, "tessera_pause_campaign").refusal is None
    w.h.clock.now = start + 299
    assert _op(gate, "tessera_resume_campaign").refusal.code == "agent_ops_too_soon"
    w.h.clock.now = start + 300
    assert _op(gate, "tessera_resume_campaign").refusal is None
    for _ in range(4):
        assert _op(gate, "tessera_cancel_campaign_stage", stage_key="train").refusal is None
    assert len(inner.sent) == 6
    assert _op(gate, "tessera_cancel_campaign").refusal.code == "agent_ops_rate"
    w.h.clock.now = start + 3601  # the first operation left the hour
    assert _op(gate, "tessera_cancel_campaign").refusal is None
    outcomes = [(r["action"], r["outcome"]) for r in _records(w)]
    assert outcomes.count(("resume", "refused")) == 1
    assert outcomes.count(("cancel", "refused")) == 1 and outcomes[-1] == ("cancel", "done")


def test_host_sealed_and_money_tools_stay_out(tmp_path):
    w, inner, gate = _gate(tmp_path, sealed_scopes=("snap_sealed",))
    found = _op(gate, "tessera_cancel_campaign", note="snap_sealed")
    assert found.refusal.code == "sealed_partition" and inner.sent == []
    assert _records(w)[-1]["code"] == "sealed_partition"
    from tessera_control.tool_registry_platform import LOOP_CALLABLE_TOOLS

    assert "tessera_reduce_campaign_budget" not in LOOP_CALLABLE_TOOLS
    money = {
        "tessera_reduce_campaign_budget",
        "tessera_approve_campaign",
        "tessera_issue_reasoning_grant",
        "tessera_create_approval_delegation",
    }
    assert not money & LOOP_CALLABLE_TOOLS
    assert {t for t in LOOP_CALLABLE_TOOLS if "budget" in t} == {
        "read_agent_budget",
        "tessera_campaign_budget",
    }


def test_host_audits_a_no_op_and_a_platform_refusal(tmp_path):
    w, inner, gate = _gate(tmp_path, answer={"already_finished": True})
    assert _op(gate, "tessera_cancel_campaign").refusal is None
    inner.answer = Refusal("conflict", "Only a running campaign can be steered this way.")
    assert _op(gate, "tessera_pause_campaign").refusal.code == "conflict"
    assert [(r["action"], r["outcome"]) for r in _records(w)] == [
        ("cancel", "noop"),
        ("pause", "refused"),
    ]


def test_host_stage_retry_rules_and_its_new_proposal(tmp_path):
    w, inner, gate = _gate(tmp_path, max_live_campaigns=2)
    view = {"stages": [{"stage_key": "train", "status": "failed", "latest_attempt": None}]}
    w.layers.stage_status = lambda campaign_id: view
    retry = "tessera_rerun_campaign"
    assert _op(gate, retry, mode="identical").refusal.code == "agent_retry_mode"
    assert _op(gate, retry).refusal.code == "agent_retry_mode"  # no cap
    assert _op(gate, retry, budget_cap_cents=101).refusal.code == "agent_retry_not_infra"
    view["stages"][0]["latest_attempt"] = {"failure_class": "salad_not_passed"}
    assert _op(gate, retry, budget_cap_cents=10).refusal.code == "agent_retry_not_infra"
    view["stages"][0]["latest_attempt"] = {"failure_class": "infra_salad_reallocated"}
    assert _op(gate, retry, budget_cap_cents=101).refusal.code == "agent_cap_campaign"
    assert inner.sent == []
    inner.answer = {"id": "cmp-2", "spec_digest": "d" * 64}
    assert _op(gate, retry, budget_cap_cents=10).refusal is None
    assert inner.sent[-1][1]["budget_cap_cents"] == 10
    new = w.budget.proposals.by_campaign("cmp-2")
    assert new["state"] == "submitted" and new["est_cost_cents"] == 10
    assert new["hypothesis"].startswith("Retry of ") and new["tests"] == ["train"]
    assert w.budget.compute_charged()[0] == 80 + 10  # it counts against the compute caps
    # The same retry again (another key) is not a second campaign.
    assert _op(gate, retry, key="k2", budget_cap_cents=10).refusal.code == (
        "agent_proposal_submitted"
    )
    w.layers.stage_status = lambda campaign_id: (_ for _ in ()).throw(LookupError("x"))
    assert _op(gate, retry, key="k3", budget_cap_cents=9).refusal.code == "agent_policy_unavailable"


def test_host_limit_is_lower_only(tmp_path):
    w, inner, gate = _gate(tmp_path, max_concurrent_stages=4)
    w.layers.campaign = (2, "agent")
    tool = "tessera_limit_campaign_concurrency"
    assert _op(gate, tool, max_concurrent_stages=3).refusal.code == "agent_cap_concurrency"
    assert _op(gate, tool, max_concurrent_stages=1).refusal is None
    (refused, done) = _records(w)
    assert (refused["outcome"], done["outcome"], done["max_concurrent_stages"]) == (
        "refused",
        "done",
        1,
    )


# -- the digest --------------------------------------------------------------------------------


def test_actions_render_in_plain_words_deterministically():
    at = datetime(2026, 12, 6, 3, 5, tzinfo=UTC).timestamp()
    name = "Does the larger basis set lower validation error?"
    records = [
        {
            "action": "pause",
            "outcome": "done",
            "campaign_id": "c1",
            "campaign_name": name,
            "reason": "three heartbeat give-ups in ten minutes",
            "at": at,
        },
        {"action": "resume", "outcome": "done", "campaign_id": "c1", "at": at + 420},
        {
            "action": "resume",
            "outcome": "refused",
            "code": "agent_ops_too_soon",
            "campaign_id": "c1",
            "campaign_name": name,
            "at": at + 60,
        },
        {
            "action": "cancel_stage",
            "outcome": "refused",
            "code": "not_own_campaign",
            "campaign_id": "c9",
            "stage_key": "train",
            "at": at + 900,
        },
        {
            "action": "limit",
            "outcome": "done",
            "campaign_id": "c1",
            "campaign_name": name,
            "max_concurrent_stages": 1,
            "reason": "spread the work",
            "at": at + 1000,
        },
    ]
    lines = render_actions(records)
    assert lines == [
        f'Paused campaign "{name}" at 3:05 AM UTC because three heartbeat give-ups in ten '
        "minutes; resumed 3:12 AM UTC.",
        f'I tried to resume campaign "{name}" at 3:06 AM UTC and was refused because it was '
        "less than five minutes after I paused it.",
        "I tried to cancel stage train of a campaign that is not mine at 3:20 AM UTC and was "
        "refused because it is not one of my campaigns.",
        f'Lowered campaign "{name}" to 1 stage(s) at once at 3:21 AM UTC because spread the work.',
    ]
    assert render_actions(list(reversed(records))) == lines
    for line in lines:
        assert "agent_" not in line and "c1" not in line and "tessera_" not in line


# -- the exit-1 identical-output rule inside the server's retry check ----------------------------


def _log(sha=None):
    """A closed container-log record (digest only is read); None sha = empty output."""
    if sha is None:
        from tessera_control.salad_container_log import _empty

        return _empty()
    import hashlib

    return {
        "outcome": "read",
        "untrusted": True,
        "lines": [sha],
        "truncated": False,
        "sha256": hashlib.sha256(sha.encode("ascii")).hexdigest(),
    }


def _crash(s, attempt_id, *, exit_code=1, stop=True, phase="settled", log="empty", receipt=True):
    s.env.execute(
        "UPDATE campaign_stage_attempts SET exit_code=?, failure_class=? WHERE id=?",
        exit_code,
        "salad_container_exited_nonzero",
        attempt_id,
    )
    body = None
    if receipt:
        body = {"stop_confirmed": stop}
        if log is not None:
            body["container_log"] = _log(None) if log == "empty" else _log(log)
        body = json.dumps(body)
    s.env.execute(
        "INSERT INTO campaign_salad_attempts (attempt_id, phase, live_receipt_json, revision, "
        "updated_at) VALUES (?, ?, ?, 1, '2026-12-05T00:00:00Z')",
        attempt_id,
        phase,
        body,
    )


def _earlier(s, log):
    """An earlier exit-1 crash in the same organization with the given output."""
    s.env.execute("UPDATE campaign_stage_attempts SET attempt=2 WHERE id='att_a'")
    s.env.execute(
        "INSERT INTO campaign_stage_attempts (id, campaign_id, stage_key, attempt, status, "
        "hold_cents, revision, created_at, updated_at) VALUES ('att_old', ?, 'a', 1, "
        "'failed_permanent', 0, 1, '2026-12-04T00:00:00Z', '2026-12-04T00:00:00Z')",
        s.cid,
    )
    _crash(s, "att_old", log=log)


def _exit1_world(tmp_path):
    s = Steer(tmp_path, stages=("a",))
    _host(s, s.agent)
    _attempted(s)
    _finished(s, {"a": "salad_container_exited_nonzero"}, infra_retries=5)
    return s


def _refused(s):
    with pytest.raises(ToolRefused) as refused:
        _retry(s, s.agent)
    return refused.value


@pytest.mark.parametrize(
    "kw, earlier, ok",
    [
        ({"log": "empty"}, None, True),  # exit 1, empty output
        ({"log": "seen output"}, "seen output", True),  # exit 1, a sha seen on an earlier crash
        ({"log": "new output"}, "other output", False),  # exit 1, a new sha
        ({"log": "new output"}, None, False),
        ({"exit_code": 2}, None, False),  # another exit code
        ({"exit_code": 137}, None, False),
        ({"exit_code": None}, None, False),
        ({"stop": False}, None, False),  # stop unconfirmed
        ({"phase": "awaiting_charge"}, None, False),  # exposure still open
        ({"log": None}, None, False),  # output digest missing
        ({"receipt": False}, None, False),  # receipt missing
    ],
)
def test_exit1_retry_boundaries(tmp_path, kw, earlier, ok):
    s = _exit1_world(tmp_path)
    if earlier is not None:
        _earlier(s, earlier)
    _crash(s, "att_a", **kw)
    if ok:
        assert _retry(s, s.agent) == "exit1_identical"
    else:
        assert _refused(s).code == "retry_exit1_identical"


def test_exit1_third_rerun_is_refused(tmp_path):
    s = _exit1_world(tmp_path)
    _crash(s, "att_a")
    for n in range(2):
        s.env.execute(
            "INSERT INTO events (org_id, project_id, event_type, resource_revision, "
            "actor_principal_id, payload_json, created_at) SELECT org_id, project_id, "
            "'campaign.rerun_submitted', 1, ?, ?, '2026-12-05T00:00:00Z' FROM campaigns "
            "WHERE id=?",
            s.agent["id"],
            json.dumps(
                {
                    "campaign_id": s.cid,
                    "rerun_of": s.cid,
                    "mode": "failed_stages",
                    "retried_stages": ["a"],
                    "agent_rule": "exit1_identical",
                    "n": n,
                }
            ),
            s.cid,
        )
    refused = _refused(s)
    assert refused.code == "retry_exit1_identical" and "rerun_limit" in str(refused)


def test_infra_class_still_retried_and_scientific_refused(tmp_path):
    s = Steer(tmp_path, stages=("a",))
    _host(s, s.agent)
    _attempted(s)
    _finished(s, {"a": "infra_salad_reallocated"})
    assert _retry(s, s.agent) is True
    _finished(s, {"a": "salad_not_passed"})
    assert _refused(s).code == "agent_retry_not_infra"


def test_host_precheck_lets_only_exit_1_crashes_through():
    from tessera_control.agent_campaign_ops import retryable_failure

    crash = "salad_container_exited_nonzero"
    assert retryable_failure(crash, 1) and not retryable_failure(crash, 2)
    assert not retryable_failure(crash, None) and not retryable_failure(crash, True)
    assert retryable_failure("infra_salad_reallocated") and not retryable_failure("task_failed")



def test_two_concurrent_agent_reruns_cannot_both_pass_the_retry_budget(tmp_path, monkeypatch):
    """Review round 1: a loop agent's retry limits (the tree's agent retry budget, the exit-1
    rerun count, the rate guard) are counted again inside the submit's write transaction. Two
    requests both pass the read-side check; the second to commit is refused."""
    from test_campaign_rerun import ACTIONS, _failed_after_one_success, _rerun

    from tessera_control import campaign_provider_worker as worker
    from tessera_control import campaign_store

    world, cid = _failed_after_one_success(tmp_path)
    try:
        env = world.env
        agent = env.agent(ACTIONS, "steerer")
        s = SimpleNamespace(env=env, cid=cid)
        _host(s, agent)
        spec = json.loads(world.row("SELECT spec_json FROM campaigns WHERE id=?", cid)["spec_json"])
        for stage in spec["stages"]:
            stage.setdefault("retry", {})["infra_retries"] = 1  # one agent retry in the tree
        env.execute("UPDATE campaigns SET spec_json=? WHERE id=?", json.dumps(spec), cid)
        env.execute(
            "UPDATE campaign_stage_attempts SET failure_class='infra_salad_reallocated' "
            "WHERE campaign_id=? AND stage_key='b'",
            cid,
        )
        body = {"mode": "failed_stages", "budget_cap_cents": 1, "reason": "infra retry"}
        real = campaign_store.load_source
        inner: list = []

        def racing(connection, campaign):
            # The first request's read-side check passed; a second request runs to the end.
            if not inner:
                inner.append(None)
                inner[0] = _rerun(world, agent, cid, "rerun-b", **body)
            return real(connection, campaign)

        monkeypatch.setattr(campaign_store, "load_source", racing)
        with pytest.raises(ToolRefused) as refused:
            _rerun(world, agent, cid, "rerun-a", **body)
        assert inner and inner[0][0] == 201  # the second request committed
        assert refused.value.code == "agent_retry_budget"
        reruns = [e for e in env.events("campaign.rerun_submitted")
                  if e["payload"].get("rerun_of") == cid]
        assert len(reruns) == 1  # nothing from the refused request
    finally:
        worker.register_from_config(None)
