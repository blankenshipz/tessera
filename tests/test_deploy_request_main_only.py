"""A queued deploy runs only from local main, so create refuses any other checkout (ADR 0261)."""

from __future__ import annotations

import subprocess

import pytest
from test_deploy_request import World

from tessera_control import deploy_request
from tessera_control.deploy_request import RequestRefused

pytestmark = pytest.mark.real_main_only


def _repo(world):
    repo = world.root / "repo"

    def git(*args):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    (repo / "f").write_text("x")
    git("add", "f")
    git("commit", "-qm", "one")
    head = git("rev-parse", "HEAD")
    world.plan = world.write_plan(source_revision=head)
    world.head = head
    return git, head


def _records(world):
    return deploy_request.list_requests(world.state)


def test_a_non_main_checkout_is_refused_and_writes_no_record(tmp_path):
    world = World(tmp_path)
    git, head = _repo(world)
    git("checkout", "-q", "-b", "merge-branch")
    with pytest.raises(RequestRefused, match="main_only") as raised:
        world.create(release=head)
    assert "merge-branch" in str(raised.value)
    assert str(tmp_path) not in str(raised.value)
    assert _records(world) == []


def test_a_detached_checkout_is_refused(tmp_path):
    world = World(tmp_path)
    git, head = _repo(world)
    git("checkout", "-q", "--detach")
    with pytest.raises(RequestRefused, match="main_only"):
        world.create(release=head)
    assert _records(world) == []


def test_a_main_checkout_at_the_release_is_created(tmp_path):
    world = World(tmp_path)
    _git, head = _repo(world)
    record = world.create(release=head)
    assert record["status"] == "pending"
    assert [r["request_id"] for r in _records(world)] == [record["request_id"]]
