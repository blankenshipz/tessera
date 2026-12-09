"""A preview digest commits at most once (ADR 0201); synthetic data only, no network."""

from __future__ import annotations

from datetime import timedelta

import pytest
from test_agent_tool_preview_commit import World

from tessera_control import agent_tool_preview as ap


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def bearer(name):
    return {"Authorization": f"Bearer synthetic-{name}-token-" + "x" * 30}


def commit_as(world, headers, arguments, digest, key="k1", project=None):
    path = f"/projects/{project or world.project}/agent-tools/{'tessera_submit_campaign'}/commit"
    return world.client.post(
        path,
        json={"arguments": arguments, "preview_digest": digest},
        headers={**headers, "Idempotency-Key": key},
    )


def bound_key(world):
    return world.rows("SELECT committed_key FROM agent_tool_previews")[0][0]


def test_second_key_is_refused_and_same_key_replays(world):
    args = world.args()
    digest = world.preview(args).json()["preview_digest"]
    first = world.commit(args, digest, key="key-a")
    assert first.status_code == 201, first.text
    second = world.commit(args, digest, key="key-b")
    assert second.status_code == 409 and second.json()["code"] == "preview_used"
    assert world.rows("SELECT count(*) FROM campaigns") == [(1,)]
    again = world.commit(args, digest, key="key-a")
    assert again.status_code == 201
    assert again.json()["replayed"] is True
    assert again.json()["result"] == first.json()["result"]
    assert world.rows("SELECT count(*) FROM campaigns") == [(1,)]
    assert bound_key(world) == "key-a"


def test_repreview_after_commit_does_not_reopen_digest(world):
    args = world.args()
    digest = world.preview(args).json()["preview_digest"]
    assert world.commit(args, digest, key="key-a").status_code == 201
    before = world.state_digest()
    again = world.preview(args)
    assert again.status_code == 200, again.text
    body = again.json()
    assert body["preview_digest"] is None and body["expires_at"] is None
    assert body["refusal"]["code"] == "preview_used"
    assert bound_key(world) == "key-a"
    assert world.state_digest() == before
    assert world.commit(args, digest, key="key-b").json()["code"] == "preview_used"
    assert world.rows("SELECT count(*) FROM campaigns") == [(1,)]


def test_refused_commit_does_not_burn_the_binding(world):
    args = world.args()
    world.set_limit(100)
    digest = world.preview(args).json()["preview_digest"]
    world.set_limit(5)
    refused = world.commit(args, digest, key="key-a")
    assert refused.json()["code"] == "budget_exceeded"
    assert bound_key(world) is None
    world.set_limit(100)
    ok = world.commit(args, digest, key="key-b")
    assert ok.status_code == 201, ok.text
    assert bound_key(world) == "key-b"


def test_adapter_failure_releases_binding_and_reraises(world, monkeypatch):
    args = world.args()
    digest = world.preview(args).json()["preview_digest"]
    adapter = ap.SubmitCampaignAdapter(world.env.store)
    owner = world.env.owner
    ctx = ap.CallContext(owner, world.project, world.db)

    def boom(*_a, **_k):
        raise ap.ToolRefused("self_approval", "nope")

    monkeypatch.setattr(adapter, "commit", boom)
    with pytest.raises(ap.ToolRefused) as refused:
        ap.commit(adapter, ctx, args, digest, "key-a")
    assert refused.value.code == "self_approval"
    assert bound_key(world) is None


def test_another_principals_preview_is_not_committable(world):
    args = world.args()
    digest = world.preview(args).json()["preview_digest"]
    world.env.human()
    before = world.state_digest()
    response = commit_as(world, bearer("human"), args, digest)
    assert response.status_code in (403, 409), response.text
    assert response.json()["code"] in {"preview_required", "forbidden"}
    assert world.state_digest() == before
    assert world.rows("SELECT count(*) FROM campaigns") == [(0,)]
    assert bound_key(world) is None


def test_another_orgs_preview_is_not_committable(world):
    args = world.args()
    digest = world.preview(args).json()["preview_digest"]
    other = world.env.other_org_human()
    before = world.state_digest()
    headers = {"Authorization": f"Bearer {other['token']}"}
    into_ours = commit_as(world, headers, args, digest)
    assert into_ours.status_code in (403, 404, 409), into_ours.text
    into_theirs = commit_as(world, headers, args, digest, project="project_other_org")
    assert into_theirs.status_code in (403, 404, 409), into_theirs.text
    assert into_theirs.json()["code"] in {"preview_required", "forbidden", "not_found"}
    assert world.state_digest() == before
    assert world.rows("SELECT count(*) FROM campaigns") == [(0,)]
    assert bound_key(world) is None


def test_expiry_stays_authoritative(world, monkeypatch):
    args = world.args()
    shown = world.preview(args).json()
    digest = shown["preview_digest"]
    row_created = world.rows("SELECT created_at FROM agent_tool_previews")[0][0]
    created = ap.datetime.fromisoformat(row_created.replace("Z", "+00:00"))
    monkeypatch.setattr(ap, "_now", lambda: created + timedelta(minutes=15, seconds=1))
    late = world.commit(args, digest, key="key-a")
    assert late.status_code == 409 and late.json()["code"] == "preview_expired"
    assert bound_key(world) is None
    monkeypatch.setattr(ap, "_now", lambda: created + timedelta(minutes=14, seconds=59))
    ok = world.commit(args, digest, key="key-a")
    assert ok.status_code == 201, ok.text
    assert world.rows("SELECT count(*) FROM campaigns") == [(1,)]
