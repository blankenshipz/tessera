"""What the agent host prints when it refuses a file for who owns it or who may write it: a code of
its own, never a path or a content."""

from __future__ import annotations

import json
import os

import pytest

from tessera_agent import agent_supervisor
from tessera_agent.agent_policy import PolicyError, load_policy
from tessera_agent.agent_supervisor import ProfileError, _safe_code, read_platform_manifest

UID = os.getuid()
SECRET = "synthetic-content-1f7c"


@pytest.fixture
def manifest(tmp_path):
    directory = tmp_path / "agents"
    directory.mkdir()
    directory.chmod(0o755)
    path = directory / "manifest.json"
    path.write_text(json.dumps({"tools": [], "note": SECRET}))
    path.chmod(0o644)
    return path


def _other_owner(path):
    return {"trusted_uids": (UID + 1,)}


def _writable(path):
    path.chmod(0o664)
    return {}


def _open_directory(path):
    path.parent.chmod(0o777)
    return {}


def _gone(path):
    path.unlink()
    return {}


def _link(path):
    target = path.with_name("target.json")
    path.rename(target)
    path.symlink_to(target)
    return {}


@pytest.mark.parametrize(
    "spoil,problem",
    [
        (_other_owner, "directory_owner_untrusted"),
        (_writable, "writable_by_others"),
        (_open_directory, "directory_writable_by_others"),
        (_gone, "unreadable"),
        (_link, "not_a_regular_file"),
    ],
)
def test_each_problem_has_its_own_code(manifest, spoil, problem):
    options = {"trusted_uids": (UID,), **spoil(manifest)}
    with pytest.raises(ProfileError) as refused:
        read_platform_manifest(manifest, **options)
    assert _safe_code(refused.value) == f"platform_manifest_{problem}"
    with pytest.raises(PolicyError) as refused:
        load_policy(manifest, **options)
    assert _safe_code(refused.value) == f"policy_file_{problem}"


def test_a_file_of_another_owner_in_a_trusted_directory(manifest, monkeypatch):
    real = os.lstat

    def lstat(path, **kw):
        found = real(path, **kw)
        return os.stat_result((*found[:4], UID + 1, *found[5:10])) if path == manifest else found

    monkeypatch.setattr(os, "lstat", lstat)
    with pytest.raises(ProfileError, match="trusted operator") as refused:
        read_platform_manifest(manifest, trusted_uids=(UID,))
    assert _safe_code(refused.value) == "platform_manifest_owner_untrusted"


@pytest.mark.skipif(UID == 0, reason="the files of the tests would be root's, which is trusted")
def test_the_service_prints_the_code_and_exits_78(manifest, tmp_path, monkeypatch, capsys):
    from tessera_agent import agent_credential_guard

    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_TESSERA_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    credentials = tmp_path / "credentials"
    credentials.mkdir(mode=0o700)
    (credentials / "agent-token").write_text("token")
    (credentials / "agent-token").chmod(0o600)
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(credentials))
    monkeypatch.setattr(agent_credential_guard, "check_agent_credential", lambda transport: None)
    code = agent_supervisor.main(
        ["once", "--agents-dir", str(manifest.parent), "--state-dir", str(tmp_path / "state"),
         "--control-url", "http://127.0.0.1:1", "--destination", "agents.local",
         "--manifest", str(manifest)]
    )  # fmt: skip
    printed = capsys.readouterr()
    assert code == 78 and printed.out == ""
    assert printed.err == (
        "tessera-agents: start refused (platform_manifest_directory_owner_untrusted)\n"
    )


def test_free_text_and_odd_codes_are_still_hidden():
    for error in (
        ValueError("the file /etc/x is wrong"),
        ProfileError("the agent profile is not JSON"),
        ProfileError("x", "not a code: /etc/x"),
    ):
        assert _safe_code(error) == "refused"
    assert _safe_code(ProfileError("catalog_digest_mismatch")) == "catalog_digest_mismatch"
