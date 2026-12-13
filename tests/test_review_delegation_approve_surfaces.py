"""ADR 0302 on the other approve surfaces: ``tessera agent approve`` and the MCP client behind
``tessera_approve_campaign`` carry ``review_delegation_id`` / ``no_review_delegation`` exactly as
the main CLI does, so an approver holding a covering review delegation is never stuck.

The MCP tool module needs the ``mcp`` extra; these tests drive ``tessera_mcp.client`` directly so
they run without it. Synthetic fixtures only: the real store, no provider call.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_owner_bound_review_delegation import Direct

from tessera_control.agent_talk_cli import _approve
from tessera_control.cli import parser
from tessera_control.store import Conflict, canonical_digest
from tessera_mcp.client import ControlClient, ControlError
from tessera_mcp.config import Config

PROPOSAL = "prop_1"


@pytest.fixture
def world(tmp_path):
    return Direct(tmp_path)


def _store_post(world: Direct, campaign_id: str, body: dict, key: str) -> tuple[int, dict]:
    """POST /campaigns/{id}/approve against the real store; a refusal is a 409."""
    try:
        return world.env.store.approve_campaign(
            world.human, campaign_id, key, canonical_digest(body), body
        )
    except Conflict as error:
        return 409, {"detail": str(error)}


def _status(world: Direct, submitted: dict) -> str:
    return world.row("SELECT status FROM campaigns WHERE id=?", submitted["id"])["status"]


# ---- tessera agent approve ----------------------------------------------------------------


def _agent_approve(world: Direct, submitted: dict, *extra: str):
    arguments = parser().parse_args(
        ["agent", "approve", PROPOSAL, "--expected-spec-digest", submitted["spec_digest"],
         "--owner-header", "unused", "--project-id", world.env.project["id"], *extra]
    )  # fmt: skip
    sent: list[dict] = []

    def transport(method, path, body=None, key=None):
        if method == "GET" and path.endswith(f"/agent-experiment-proposals/{PROPOSAL}"):
            return 200, {"id": PROPOSAL, "campaign_id": submitted["id"]}
        if method == "GET" and path == f"/campaigns/{submitted['id']}":
            return 200, {"revision": submitted["revision"], "project_id": None}
        assert (method, path) == ("POST", f"/campaigns/{submitted['id']}/approve")
        sent.append(body)
        return _store_post(world, submitted["id"], body, key)

    printed: list[str] = []
    code = _approve(
        arguments, transport, "/projects/p", "agent-approve-" + str(len(extra)), printed.append
    )
    return code, sent


def test_agent_approve_bare_is_refused_while_a_delegation_covers(world, capsys):
    world.delegate()
    submitted = world.submit()
    code, (body,) = _agent_approve(world, submitted)
    assert code == 1
    assert "review_delegation_id" not in body and "no_review_delegation" not in body
    assert "review_delegation_not_named" in capsys.readouterr().err
    assert world.counts(submitted["id"]) == (0, 0, 0)


def test_agent_approve_no_review_delegation_approves(world):
    world.delegate()
    submitted = world.submit()
    code, (body,) = _agent_approve(world, submitted, "--no-review-delegation")
    assert code == 0
    assert body["no_review_delegation"] is True and "review_delegation_id" not in body
    assert _status(world, submitted) == "running"
    assert world.events("campaign.review_delegation_bound") == []


def test_agent_approve_review_delegation_id_binds_it(world):
    delegation = world.delegate()
    code, (body,) = _agent_approve(
        world, world.submit(), "--review-delegation-id", delegation["id"]
    )
    assert code == 0
    assert body["review_delegation_id"] == delegation["id"]
    assert "no_review_delegation" not in body
    (bound,) = world.events("campaign.review_delegation_bound")
    assert bound["delegation_id"] == delegation["id"]


# ---- the MCP client (tessera_approve_campaign) ----------------------------------------------


def _client_approve(world: Direct, tmp_path, submitted: dict, **options):
    reference = tmp_path / "token"
    reference.write_text("synthetic-token")
    reference.chmod(0o600)
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == (
            "POST",
            f"/campaigns/{submitted['id']}/approve",
        )
        body = json.loads(request.content)
        sent.append(body)
        status, answer = _store_post(
            world, submitted["id"], body, request.headers["Idempotency-Key"]
        )
        return httpx.Response(status, json=answer)

    client = ControlClient(
        Config("http://127.0.0.1:8765", reference, "proj1", "dest"), httpx.MockTransport(handler)
    )
    call = client.approve_campaign(
        submitted["id"], submitted["revision"], submitted["spec_digest"], "mcp-approve-1", **options
    )
    return asyncio.run(call), sent


def test_mcp_client_bare_is_refused_while_a_delegation_covers(world, tmp_path):
    world.delegate()
    submitted = world.submit()
    with pytest.raises(ControlError, match="409"):
        _client_approve(world, tmp_path, submitted)
    assert world.counts(submitted["id"]) == (0, 0, 0)


def test_mcp_client_no_review_delegation_approves(world, tmp_path):
    world.delegate()
    submitted = world.submit()
    answer, (body,) = _client_approve(world, tmp_path, submitted, no_review_delegation=True)
    assert body["no_review_delegation"] is True and "review_delegation_id" not in body
    assert answer["status"] == "running" == _status(world, submitted)
    assert world.events("campaign.review_delegation_bound") == []


def test_mcp_client_review_delegation_id_binds_it(world, tmp_path):
    delegation = world.delegate()
    _answer, (body,) = _client_approve(
        world, tmp_path, world.submit(), review_delegation_id=delegation["id"]
    )
    assert body["review_delegation_id"] == delegation["id"]
    assert "no_review_delegation" not in body
    (bound,) = world.events("campaign.review_delegation_bound")
    assert bound["delegation_id"] == delegation["id"]


def test_mcp_client_omits_unset_options(world, tmp_path):
    _answer, (body,) = _client_approve(world, tmp_path, world.submit())
    assert set(body) == {"expected_revision", "expected_spec_digest"}
