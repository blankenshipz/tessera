"""``tessera campaign launch`` (ADR 0272): submit with one agent credential, ask for a delegated
approval with another, and refuse to run with the root owner credential or a person's.

The real control app in-process (TestClient as the transport); synthetic credentials only.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_approval_delegations import later, terms

from tessera_control.agent_credential_guard import EXIT_CREDENTIAL_REFUSED
from tessera_control.api import create_app
from tessera_control.delegated_decisions import DECIDE_SCOPE, DelegatedDecisionStore
from tessera_control.delegated_launch import SAME_CREDENTIAL, run_launch
from tessera_control.store import canonical_digest

SUBMIT_ACTIONS = ["campaign:submit", "campaign:read"]
DECIDE_ACTIONS = [DECIDE_SCOPE, "campaign:read"]


class Launcher:
    def __init__(self, tmp_path: Path):
        from test_delegated_decisions import World

        self.world = World(tmp_path)
        self.env = self.world.env
        self.env.human()  # signs the delegation
        self.client = TestClient(create_app(self.env.state))
        self.dir = tmp_path / "headers"
        self.dir.mkdir()
        self.spec_path = tmp_path / "spec.json"
        self.spec = self.env.spec(budget_cap_cents=10)
        self.spec_path.write_text(json.dumps(self.spec))
        self.calls: list[tuple[str, str, str]] = []

    def header(self, name: str, token: str) -> Path:
        path = self.dir / name
        path.write_text(f"Authorization: Bearer {token}\n")
        path.chmod(0o600)
        return path

    def agent_header(self, name: str, actions: list[str]) -> Path:
        self.env.agent(actions, name=name)
        return self.header(name, f"synthetic-{name}-token-" + "x" * 30)

    def human_header(self) -> Path:
        self.env.human("person")
        return self.header("person", "synthetic-person-token-" + "x" * 30)

    def owner_header(self) -> Path:
        return self.env.state / "owner.header"  # the root owner credential file itself

    def delegation(self, digest: str, launches: int = 1) -> dict:
        body = {
            "terms": terms(
                launch_plan={"items": [{"spec_digest": digest, "max_launches": launches}]}
            ),
            "expires_at": later(),
        }
        store = DelegatedDecisionStore(self.env.state)
        status, record = store.create_approval_delegation(
            self.env.human(), self.env.project["id"], "sign-1", canonical_digest(body), body
        )
        assert status == 201
        return record

    def planned_digest(self) -> str:
        """The digest control gives this spec: submit it once out of band and read it back."""
        agent = self.env.agent(SUBMIT_ACTIONS, name="probe")
        return self.env.submit(agent, self.spec)["spec_digest"]

    def transport(self, origin: str, authorization: str):
        headers = {"Authorization": authorization, "X-Agent-Destination": "planner.local"}

        def call(method, path, body=None, key=None):
            extra = {"Idempotency-Key": key} if key else {}
            self.calls.append((method, path.split("?")[0], authorization[-12:]))
            response = self.client.request(method, path, json=body, headers={**headers, **extra})
            try:
                return response.status_code, response.json()
            except ValueError:
                return response.status_code, None

        return call

    def run(self, submit: Path, approve: Path, delegation_id: str = "deleg_none", **over) -> int:
        arguments = argparse.Namespace(
            project_id=self.env.project["id"],
            spec=self.spec_path,
            delegation_id=delegation_id,
            submit_header=submit,
            approve_header=approve,
            agent_destination="planner.local",
            control_url="http://127.0.0.1:8765",
            idempotency_key=over.get("key", "launch-test"),
        )
        return run_launch(arguments, transport_factory=self.transport)

    def campaigns(self) -> int:
        return self.env.query("SELECT COUNT(*) FROM campaigns")[0][0]

    def writes(self) -> list[tuple[str, str, str]]:
        return [call for call in self.calls if call[0] != "GET"]


@pytest.fixture
def launcher(tmp_path):
    return Launcher(tmp_path)


def _last_json(captured: str) -> dict:
    return json.loads(captured.strip().splitlines()[-1])


@pytest.mark.parametrize("which", ["submit", "approve"])
def test_the_root_owner_credential_is_refused_before_anything_is_sent(launcher, capsys, which):
    agent = launcher.agent_header("launcher", SUBMIT_ACTIONS)
    owner = launcher.owner_header()
    before = launcher.campaigns()
    submit, approve = (owner, agent) if which == "submit" else (agent, owner)
    assert launcher.run(submit, approve) == EXIT_CREDENTIAL_REFUSED
    assert launcher.writes() == []  # only the whoami reads were made
    assert launcher.campaigns() == before
    err = capsys.readouterr().err
    assert _last_json(err) == {"error": "credential_refused", "code": "owner_credential_refused"}
    assert "Bearer" not in err and "synthetic" not in err


def test_a_persons_session_is_refused(launcher, capsys):
    agent = launcher.agent_header("launcher", SUBMIT_ACTIONS)
    assert launcher.run(agent, launcher.human_header()) == EXIT_CREDENTIAL_REFUSED
    assert launcher.writes() == []
    assert _last_json(capsys.readouterr().err)["code"] == "owner_credential_refused"


def test_the_same_credential_for_both_steps_is_refused(launcher, capsys):
    agent = launcher.agent_header("launcher", SUBMIT_ACTIONS + [DECIDE_SCOPE])
    copy = launcher.header("copy", "synthetic-launcher-token-" + "x" * 30)
    assert launcher.run(agent, copy) == EXIT_CREDENTIAL_REFUSED
    assert launcher.calls == []
    assert _last_json(capsys.readouterr().err)["code"] == SAME_CREDENTIAL


def test_a_planned_launch_is_submitted_and_approved_with_agent_credentials(launcher, capsys):
    digest = launcher.planned_digest()
    delegation = launcher.delegation(digest, launches=2)
    submit = launcher.agent_header("launcher", SUBMIT_ACTIONS)
    approve = launcher.agent_header("decider", DECIDE_ACTIONS)
    assert launcher.run(submit, approve, delegation["id"]) == 0
    result = _last_json(capsys.readouterr().out)
    assert result["step"] == "approved" and result["spec_digest"] == digest
    body = result["body"]
    assert body["status"] == "running" and body["approval"]["delegation_id"] == delegation["id"]
    assert body["starting_limit"]["max_concurrent_stages"] == 1
    assert "approving_principal_id" not in body["approval"]  # the agent view hides the signer
    (row,) = launcher.env.query(
        "SELECT submitted_by_principal_id FROM campaigns WHERE id=?", result["campaign_id"]
    )
    assert row[0] == launcher.env.agent(name="launcher")["id"]
    # A retry with the same key replays both steps; nothing is launched twice.
    assert launcher.run(submit, approve, delegation["id"]) == 0
    assert _last_json(capsys.readouterr().out)["campaign_id"] == result["campaign_id"]
    usage = launcher.world.store.get_approval_delegation(launcher.env.human(), delegation["id"])
    assert usage["usage"]["launch_plan"][0]["launched"] == 1


def test_a_digest_outside_the_plan_exits_one_and_the_owner_is_asked(launcher, capsys):
    delegation = launcher.delegation("e" * 64)
    submit = launcher.agent_header("launcher", SUBMIT_ACTIONS)
    approve = launcher.agent_header("decider", DECIDE_ACTIONS)
    assert launcher.run(submit, approve, delegation["id"]) == 1
    result = _last_json(capsys.readouterr().out)
    assert result["step"] == "approval_refused" and result["status"] == 409
    assert "launch_plan_digest_not_listed" in json.dumps(result["body"])
    asked = launcher.world.decisions(delegation["id"])
    assert [(d["outcome"], d["reason"]) for d in asked] == [
        ("escalated", "launch_plan_digest_not_listed")
    ]
