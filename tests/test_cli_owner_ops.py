"""`tessera owner` against the real control API (see ``test_cli_campaign_ops.ControlCli``)."""

from __future__ import annotations

import json

import pytest
from campaign_fixture import Env
from test_approval_delegations import later
from test_attempt_ledger_api import _clean_modules, _content  # noqa: F401 - autouse fixture
from test_campaign_run_attempts import _refused_campaign, world  # noqa: F401 - fixture
from test_cli_campaign_ops import ControlCli
from test_licensed_admission import POLICY
from test_reasoning_admission_record import World as ReasoningWorld

from tessera_control import cli
from tessera_control.campaign_models import parse_spec, spec_digest


@pytest.fixture
def control(tmp_path, monkeypatch, capsys):
    env = Env(tmp_path)
    return env, ControlCli(env.state, monkeypatch, capsys)


def _post(control, path, body, key):
    """A setup write with the owner credential, past the CLI."""
    name, value = control.header.read_text().strip().split(": ", 1)
    response = control.client.post(
        path,
        json=body,
        headers={name: value, "Idempotency-Key": key, "X-Tessera-Automation": "tessera-cli:setup"},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _was_a_write(control, method, path, body, label):
    sent = control.sent
    assert (sent.method, sent.path, sent.body) == (method, path, body)
    assert sent.headers["x-tessera-automation"] == f"tessera-cli:owner-{label}"
    assert sent.headers["idempotency-key"]


def test_licence_policies_are_approved_and_rejected_by_digest(control):
    _, control = control
    first, second = (
        _post(control, "/data/licence-policies", POLICY | {"max_cloud_copies": n}, f"p{n}")
        for n in (1, 2)
    )
    argv = ("owner", "licence-policy", "approve", first["policy_id"], "--expected-policy-digest")
    assert control.refused(409, *argv, "0" * 64)["code"] == "licence_policy_digest_stale"
    assert control.ok(*argv, first["policy_digest"])["status"] == "approved"
    path = f"/data/licence-policies/{first['policy_id']}/approve"
    body = {"expected_policy_digest": first["policy_digest"]}
    _was_a_write(control, "POST", path, body, "licence-policy-approve")
    rejected = control.ok(
        "owner", "licence-policy", "reject", second["policy_id"],
        "--expected-policy-digest", second["policy_digest"], "--rationale", "too many copies",
    )  # fmt: skip
    assert rejected["status"] == "rejected"
    assert control.sent.path.endswith("/reject")
    assert control.sent.body["rationale"] == "too many copies"


def test_licence_policies_are_listed_with_and_without_a_label(control):
    _, control = control
    assert control.ok("data", "licence-policies")["policies"] == []
    made = _post(control, "/data/licence-policies", POLICY, "one")
    listed = control.ok("data", "licence-policies")["policies"]
    assert [policy["policy_id"] for policy in listed] == [made["policy_id"]]
    assert (control.sent.path, control.sent.query) == ("/data/licence-policies", {})
    label = made["licence_label"]
    assert control.ok("data", "licence-policies", "--licence-label", label)["policies"] == listed
    assert control.sent.path == "/data/licence-policies"
    assert control.sent.query == {"licence_label": [label]}


def test_a_ledger_write_needs_a_persons_session(control):
    env, control = control
    argv = ("owner", "ledger", "create-program", "--name", "alpha")
    # The CLI labels itself truthfully; it never borrows the desktop's label to get through.
    assert "human_session" in control.refused(403, *argv)["detail"]
    assert control.sent.headers["x-tessera-automation"] == "tessera-cli:owner-ledger-create-program"
    control.as_person(env)
    assert control.ok(*argv)["name"] == "alpha"


def test_ledger_program_enrollment_spend_and_exclusion(control):
    env, control = control
    control.as_person(env)
    ledger = ("owner", "ledger")
    program = control.ok(*ledger, "create-program", "--name", "alpha", "--family", "f")["id"]
    body = {"name": "alpha", "family": "f"}
    _was_a_write(control, "POST", "/attempt-programs", body, "ledger-create-program")
    base = f"/attempt-programs/{program}"
    one, two, three = (
        _post(control, "/experiments", {"content": _content(title=f"Plan {n}")}, f"e{n}")["id"]
        for n in range(3)
    )
    entry = control.ok(*ledger, "enroll", program, "--experiment-id", one)
    assert entry["kind"] == "enroll"
    _was_a_write(control, "POST", base + "/experiments", {"experiment_id": one}, "ledger-enroll")
    again = control.refused(409, *ledger, "enroll", program, "--experiment-id", one)
    assert again["code"] == "already_enrolled"
    for experiment, decision in ((two, "approved"), (three, "rejected")):
        proposal = _post(
            control, base + "/enrollment-proposals", {"experiment_id": experiment}, experiment
        )
        decided = control.ok(*ledger, "decide", program, proposal["id"], "--decision", decision)
        assert decided["status"] == decision
        path = f"{base}/enrollment-proposals/{proposal['id']}/decide"
        _was_a_write(control, "POST", path, {"decision": decision}, "ledger-decide")
    spent = control.ok(
        *ledger, "spend", program, "--experiment-id", one, "--reason", "confirmatory"
    )
    assert spent["test_index"] is not None and spent["slice_spent"] > 0
    body = {"experiment_id": one, "reason": "confirmatory"}
    _was_a_write(control, "POST", base + "/spend", body, "ledger-spend")
    control.run(*ledger, "spend", program, "--campaign-id", "cmp_1")
    assert control.sent.body == {"campaign_id": "cmp_1"}
    counted = _post(
        control, base + "/attempts", {"kind": "attempt", "experiment_id": one}, "attempt"
    )
    excluded = control.ok(
        *ledger, "exclude", program, "--entry-id", counted["id"], "--reason", "wrong data"
    )
    assert excluded["reason"] == "wrong data"
    body = {"reason": "wrong data", "entry_id": counted["id"]}
    _was_a_write(control, "POST", base + "/exclusions", body, "ledger-exclude")
    version = "rexver_" + "0" * 32
    missing = control.refused(
        409, *ledger, "exclude", program, "--version-id", version, "--reason", "r"
    )
    assert missing["code"] == "exclusion_not_found"
    assert control.sent.body == {"reason": "r", "version_id": version}


@pytest.mark.parametrize("verb", ["repair", "ack"])
def test_a_ledger_refusal_is_listed_and_closed(world, monkeypatch, capsys, verb):  # noqa: F811
    campaign, _ = _refused_campaign(world, monkeypatch)
    control = ControlCli(world.env.state, monkeypatch, capsys)
    control.refused(403, "owner", "ledger", "refusals")  # the root owner credential
    control.as_person(world.env)
    (refusal,) = control.ok("owner", "ledger", "refusals")["refusals"]
    assert (refusal["campaign_id"], refusal["state"]) == (campaign, "open")
    assert "idempotency-key" not in control.sent.headers
    note = ("--note", "seen") if verb == "ack" else ()
    closed = control.ok("owner", "ledger", verb, campaign, *note)
    assert closed["state"] == {"repair": "repaired", "ack": "acknowledged"}[verb]
    suffix = {"repair": "repair", "ack": "acknowledge"}[verb]
    path = f"/operator/attempt-ledger-refusals/{campaign}/{suffix}"
    body = {"note": "seen"} if verb == "ack" else None
    _was_a_write(control, "POST", path, body, f"ledger-{verb}")
    if verb == "ack":
        # Acknowledging again replays the closed refusal; it can still be repaired.
        assert control.ok("owner", "ledger", "ack", campaign, *note) == closed
        assert control.ok("owner", "ledger", "repair", campaign)["state"] == "repaired"
    # Only a repaired refusal is final, for either verb.
    again = control.refused(409, "owner", "ledger", verb, campaign, *note)
    assert again["code"] == "refusal_not_open"


def test_submission_approval_create_sends_the_spec_file_unchanged(control, tmp_path):
    env, control = control
    spec, project = env.spec(), env.project["id"]
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec))
    create = ("owner", "submission-approval", "create", "--project-id", project)
    terms = ("--per-run-budget-cap-cents", "10", "--not-after", later(1))
    digest = spec_digest(parse_spec(spec))
    made = control.ok(
        *create, "--kind", "submit", "--spec", str(path), "--expected-spec-digest", digest, *terms
    )
    assert made["status"] == "pending"
    body = {
        "kind": "submit",
        "spec": spec,
        "expected_spec_digest": digest,
        "per_run_budget_cap_cents": 10,
        "not_after": terms[-1],
    }
    _was_a_write(
        control, "POST", f"/projects/{project}/submission-approvals", body,
        "submission-approval-create",
    )  # fmt: skip
    code, out, _ = control.run(
        *create, "--kind", "rerun", "--source-campaign-id", "none", "--mode", "failed_stages",
        "--stage-key", "s1", "--stage-key", "s2", *terms,
    )  # fmt: skip
    assert code == 1 and out["status"] == 404
    assert control.sent.body == {
        "kind": "rerun",
        "source_campaign_id": "none",
        "mode": "failed_stages",
        "stage_keys": ["s1", "s2"],
        "per_run_budget_cap_cents": 10,
        "not_after": terms[-1],
    }
    sent = len(control.requests)
    code, _, err = control.run(*create, "--kind", "submit", "--spec", "/no/such/file", *terms)
    assert (code, len(control.requests)) == (2, sent) and "Invalid arguments" in err


def test_model_spend_limits_are_set_and_shown(control):
    env, control = control
    project = env.project["id"]
    limits = ("owner", "model-spend", "set", "--project-id", project, "--provider", "*")
    control.ok(*limits, "--per-call-cents", "2.5", "--daily-cents", "20")
    body = {
        "project_id": project,
        "provider_id": "*",
        "per_call_cents": 2.5,
        "daily_cents": 20.0,
    }
    _was_a_write(control, "PUT", "/model-spend/limits", body, "model-spend-set")
    shown = control.ok("owner", "model-spend", "show", "--project-id", project, "--days", "3")
    assert (control.sent.method, control.sent.path) == ("GET", "/model-spend")
    assert control.sent.query == {"project_id": [project], "days": ["3"]}
    assert "2.5" in json.dumps(shown["limits"])
    control.refused(422, *limits, "--per-call-cents", "-1", "--daily-cents", "20")


def test_agent_loop_kill_and_clear(control):
    env, control = control
    project = env.project["id"]
    for verb, suffix in (("kill", ""), ("clear", "/clear")):
        control.ok("owner", "agent-loop", verb, "--project-id", project, "--reason", "runaway")
        path = f"/projects/{project}/agent-loop/kill{suffix}"
        _was_a_write(control, "POST", path, {"reason": "runaway"}, f"agent-loop-{verb}")
    control.refused(404, "owner", "agent-loop", "kill", "--project-id", "none", "--reason", "r")


def test_reasoning_admissions_are_listed_and_shown(tmp_path, monkeypatch, capsys):
    world = ReasoningWorld(tmp_path)  # noqa: F811
    admitted = world.admit().json()["id"]
    control = ControlCli(world.state, monkeypatch, capsys)
    base = ("owner", "reasoning-admissions")
    listed = control.ok(*base, "list", "--project-id", world.project)
    assert control.sent.path == f"/projects/{world.project}/reasoning-admissions"
    assert admitted in json.dumps(listed)
    shown = control.ok(*base, "show", admitted, "--project-id", world.project)
    assert control.sent.path == f"/projects/{world.project}/reasoning-admissions/{admitted}"
    assert shown["id"] == admitted
    control.refused(404, *base, "show", "radm_none", "--project-id", world.project)


def test_audit_pages_by_cursor(control):
    env, control = control
    env.approved()
    events = control.ok("owner", "audit")["events"]
    assert control.sent.path == "/operator/audit"
    assert control.sent.query == {"after": ["0"], "limit": ["100"]}
    assert events
    after = events[0]["cursor"]
    rest = control.ok("owner", "audit", "--after", str(after), "--limit", "2")["events"]
    assert len(rest) <= 2 and all(event["cursor"] > after for event in rest)
    control.refused(422, "owner", "audit", "--limit", "0")


def test_local_failures(control):
    _, control = control
    argv = ("owner", "ledger", "repair", "cmp_1")
    code, _, err = control.run(*argv, "--automation-label", " padded")
    assert (code, control.requests) == (2, []) and "padded" not in err
    control.failure = TimeoutError()
    code, out, err = control.run(*argv, "--idempotency-key", "k-1")
    assert (code, out) == (1, None)
    assert json.loads(err)["retryable"] is True and "k-1" in err
    control.header.chmod(0o644)
    code, _, err = control.run(*argv)
    assert code == 1 and "private regular file" in err
    for incomplete in (["owner"], ["owner", "ledger"], ["owner", "ledger", "decide", "p", "q"]):
        with pytest.raises(SystemExit) as usage:
            cli.main(incomplete)
        assert usage.value.code == 2
