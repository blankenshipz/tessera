"""The offline agents-directory check (``agent_preflight``) and the reasoning service's refusal
output: problems are named, file contents and secrets never are, and nothing is written."""

from __future__ import annotations

import json
import os

import pytest

from tessera_agent import service_startup
from tessera_agent.agent_policy import AgentPolicy, PolicyError
from tessera_agent.agent_preflight import SCOPE_NOTE, check_agents_dir, render_text

UID = os.getuid()
AGENT = "chem-researcher"
SECRET = "sk-planted-secret-value"
POLICY = {"version": 1, "agent": AGENT, "project_id": "p1"}
PROFILE = {**POLICY, "goal": f"Study {SECRET}.", "tools": ["stop"]}


def _write(path, document):
    path.write_text(document if isinstance(document, str) else json.dumps(document))
    path.chmod(0o600)
    return path


@pytest.fixture
def agents(tmp_path):
    directory = tmp_path / "agents"
    directory.mkdir(mode=0o700)
    _write(directory / f"{AGENT}.json", PROFILE)
    _write(directory / f"{AGENT}.policy.json", POLICY)
    return directory


def _snapshot(directory):
    return {
        path: (path.lstat().st_mtime_ns, path.lstat().st_mode, path.lstat().st_size)
        for path in [directory, *directory.rglob("*")]
    }


def _check(directory, **kw):
    """The report; every call also checks the scope note, no leak and no write."""
    before = _snapshot(directory) if directory.is_dir() else None
    report = check_agents_dir(directory, **{"trusted_uid": UID, **kw})
    if before is not None:
        assert _snapshot(directory) == before
    assert report["scope_note"] == SCOPE_NOTE and "does NOT verify credentials" in SCOPE_NOTE
    for output in (json.dumps(report), render_text(report)):
        assert SECRET not in output and SCOPE_NOTE in output
    return report


def _problems(report):
    found = [*report["problems"], *(p for a in report["agents"] for p in a["problems"])]
    assert report["ok"] is (not found)
    return {problem["code"]: problem for problem in found}


def test_a_valid_pair_passes(agents):
    report = _check(agents)
    assert _problems(report) == {}
    (agent,) = report["agents"]
    assert agent["agent"] == AGENT and agent["ok"] is True and agent["provider"] == "disabled"


def test_orphans_are_reported_and_other_json_is_skipped(agents):
    _write(agents / "lonely.json", {**PROFILE, "agent": "lonely"})
    _write(agents / "stray.policy.json", {**POLICY, "agent": "stray"})
    _write(agents / "platform.json", {"manifest_version": 2, "tools": []})
    report = _check(agents)
    found = _problems(report)
    assert set(found) == {"orphan_profile", "orphan_policy"}
    assert found["orphan_profile"]["file"] == "lonely.json"
    assert "lonely.policy.json" in found["orphan_profile"]["message"]
    assert found["orphan_policy"]["file"] == "stray.policy.json"
    assert report["ignored_files"] == ["platform.json"]


def test_an_agent_name_the_host_would_skip(agents):
    _write(agents / "Chem.json", PROFILE)
    _write(agents / "Chem.policy.json", POLICY)
    assert set(_problems(_check(agents))) == {"invalid_agent_name"}


def test_unknown_keys_are_named_in_both_files_at_once(agents):
    _write(agents / f"{AGENT}.json", {**PROFILE, "gaol": SECRET, "live_modle": SECRET})
    caps = {"model_cents_per_dya": SECRET, "max_live_campaigns": 1}
    _write(agents / f"{AGENT}.policy.json", {**POLICY, "caps": caps})
    found = _problems(_check(agents))
    assert found["profile_invalid"]["message"].endswith(": gaol, live_modle")
    assert "unknown caps: model_cents_per_dya (allowed: " in found["policy_invalid"]["message"]
    assert "model_cents_per_day" in found["policy_invalid"]["message"]


@pytest.mark.parametrize(
    "raw,named",
    [
        (
            {**POLICY, "zeta": SECRET, "alpha": SECRET},
            "unknown policy fields: alpha, zeta (allowed",
        ),
        ({**POLICY, "caps": {"b_cap": SECRET, "a_cap": 1}}, "unknown caps: a_cap, b_cap (allowed"),
        ({**POLICY, "auto_approve": {"x": SECRET}}, "unknown auto_approve fields: x (allowed"),
        ({**POLICY, "k\n" + "k" * 500: 1}, "unknown policy fields: k\\nk"),
    ],
)
def test_the_policy_names_unknown_keys_never_values(raw, named):
    with pytest.raises(PolicyError) as refused:
        AgentPolicy.from_dict(raw)
    text = str(refused.value)
    assert named in text and SECRET not in text and "\n" not in text and len(text) < 400


@pytest.mark.parametrize(
    "change,code",
    [({"project_id": "p2"}, "project_mismatch"), ({"agent": "other"}, "agent_name_mismatch")],
)
def test_profile_and_policy_must_agree(agents, change, code):
    _write(agents / f"{AGENT}.policy.json", {**POLICY, **change})
    assert set(_problems(_check(agents))) == {code}


@pytest.mark.parametrize("name", [f"{AGENT}.json", f"{AGENT}.policy.json"])
@pytest.mark.parametrize("mode", [0o620, 0o602])
def test_a_file_others_can_write(agents, name, mode):
    (agents / name).chmod(mode)
    found = _problems(_check(agents))
    assert set(found) == {"writable_by_others"} and found["writable_by_others"]["file"] == name


@pytest.mark.parametrize("name", [f"{AGENT}.json", f"{AGENT}.policy.json"])
def test_a_symlinked_file_even_dangling(agents, tmp_path, name):
    (agents / name).rename(tmp_path / "real.json")
    (agents / name).symlink_to(tmp_path / "real.json")
    assert set(_problems(_check(agents))) == {"symlink"}
    (tmp_path / "real.json").unlink()
    assert set(_problems(_check(agents))) == {"symlink"}


@pytest.mark.parametrize(
    "content", [f'{{"goal": "{SECRET}"', "[" * 100_000, "[]", {**PROFILE, "tools": [{"a": 1}]}]
)
def test_malformed_files_are_reported_without_their_contents(agents, content):
    _write(agents / f"{AGENT}.json", content)
    assert set(_problems(_check(agents))) <= {"profile_not_json", "profile_invalid"}
    _write(agents / f"{AGENT}.json", PROFILE)
    _write(agents / f"{AGENT}.policy.json", {**POLICY, "sealed_scopes": [{"a": SECRET}]})
    assert set(_problems(_check(agents))) == {"policy_invalid"}


def test_directory_problems(agents, tmp_path):
    assert set(_problems(_check(tmp_path / "nope"))) == {"missing"}
    assert set(_problems(_check(agents / f"{AGENT}.json"))) == {"not_a_directory"}
    link = tmp_path / "link"
    link.symlink_to(agents)
    assert set(_problems(_check(link))) == {"symlink"}
    empty = tmp_path / "empty"
    empty.mkdir(mode=0o700)
    assert set(_problems(_check(empty))) == {"no_agents"}
    agents.chmod(0o770)
    assert set(_problems(_check(agents))) == {"writable_by_others"}


def test_the_default_owner_is_root_as_for_the_host(agents):
    found = _problems(_check(agents, trusted_uid=UID + 1))
    assert "--trusted-uid" in found["untrusted_owner"]["hint"]
    assert check_agents_dir(agents)["trusted_uid"] == 0
    assert check_agents_dir(agents)["ok"] is (UID == 0)


@pytest.mark.parametrize(
    "script,code",
    [
        (None, "script_missing"),
        (SECRET, "script_not_json"),
        ("[]", "script_empty"),
        ([{"nope": SECRET}], "script_entry_invalid"),
    ],
)
def test_a_bad_script_of_a_scripted_agent(agents, tmp_path, script, code):
    path = tmp_path / SECRET  # the path is a profile value: not printed either
    raw = {**PROFILE, "provider": "scripted", "script_path": str(path)}
    _write(agents / f"{AGENT}.json", raw)
    if script is not None:
        _write(path, script)
    tmp_path.chmod(0o700)
    assert set(_problems(_check(agents))) == {code}
    _write(path, [{"text": "fine"}])
    assert _check(agents)["ok"] is True
    path.chmod(0o666)
    assert set(_problems(_check(agents))) == {"script_writable_by_others"}


# -- service_startup.main ---------------------------------------------------------------------


@pytest.fixture
def startup(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)

    def call(error=None):
        if error is not None:

            def refuse(*a):
                raise error

            monkeypatch.setattr(service_startup, "launch_spec", refuse)
        code = service_startup.main(["a2a", "--state-dir", str(tmp_path / "state")])
        captured = capsys.readouterr()
        assert code == 78 and "startup blocked" in captured.err and not captured.out
        assert "Traceback" not in captured.err and SECRET not in captured.err
        return captured.err

    return call


def test_a_refused_startup_prints_its_code(startup):
    assert "(missing_manager_credential_directory)" in startup()


@pytest.mark.parametrize(
    "error",
    [
        ValueError(SECRET),
        RuntimeError(SECRET),
        KeyError(SECRET),
        # A StartupBlocked whose text is not a fixed code is not trusted either.
        service_startup.StartupBlocked(f"token {SECRET} refused"),
    ],
)
def test_any_other_error_stays_generic(startup, error):
    assert startup(error) == (
        "Tessera service startup blocked; inspect private references and profile.\n"
    )
