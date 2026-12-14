"""Owner CLI reads: attempt ledger, budget and N, scores, holdout claims, plan seals, split
locks, dry-run validation and the HistoricalData archive status.

Every verb prints exactly what the existing read returns and writes nothing. Synthetic
programs, locks and archives only.
"""

from __future__ import annotations

import json

import pytest
from test_attempt_ledger_api import _agent, _post
from test_attempt_ledger_api import _clean_modules as _clean_ledger_modules  # noqa: F401
from test_attempt_ledger_api import _world as _ledger_world
from test_attempt_ledger_pinned_reads import SCORE, _periods
from test_plan_seals_api import HERE, _clean_modules, _lock_pin, _path, _world  # noqa: F401

from tessera_control.agent_research_review import LocalTransport
from tessera_control.cli import parser
from tessera_control.research_owner_cli import run_research_owner


def _through(http, headers, *, gets_only=True):
    """A CLI transport that sends the request through a FastAPI TestClient."""
    seen: list[tuple[str, str]] = []

    class Through(LocalTransport):
        def __call__(self, method, path, body=None, key=None):
            assert key is None
            if gets_only:
                assert method == "GET" and body is None
            seen.append((method, path))
            response = http.request(method, path, headers=headers, json=body)
            return response.status_code, response.json()

    return Through, seen


def _cli(argv, transport, capsys):
    code = run_research_owner(parser().parse_args(argv), transport_factory=transport)
    return code, json.loads(capsys.readouterr().out)


def _program_with_a_score(env, client, owner):
    program_id = _post(client, "/attempt-programs", {"name": "alpha"}, owner, "p1").json()["id"]
    reader = _agent(env, ["experiments:read"], "reader")
    proposer = _agent(env, ["experiments:propose", "experiments:read"], "scorer")
    body = {"periods": _periods(), **SCORE}
    computed = client.post(
        f"/attempt-programs/{program_id}/scores/compute", headers=reader, json=body
    ).json()
    recorded = _post(
        client,
        f"/attempt-programs/{program_id}/scores",
        {**body, "expected_result_digest": computed["result_digest"]},
        proposer,
        "sc1",
    )
    assert recorded.status_code == 201, recorded.text
    spent = _post(client, f"/attempt-programs/{program_id}/spend", {}, owner, "s1")
    assert spent.status_code == 201, spent.text
    return program_id, recorded.json()["id"]


def test_ledger_budget_and_scores_print(tmp_path, capsys):
    env, client, owner, _human = _ledger_world(tmp_path)
    program_id, score_id = _program_with_a_score(env, client, owner)
    header = str(env.state / "owner.header")
    transport, seen = _through(client, owner)
    base = f"/attempt-programs/{program_id}"
    for argv, path in (
        (["programs"], "/attempt-programs"),
        (["program", program_id], base),
        (["budget", program_id], base + "/budget"),
        (["attempts", program_id], base + "/attempts"),
        (["scores", program_id], base + "/scores"),
        (["score", program_id, score_id], f"{base}/scores/{score_id}"),
    ):
        code, printed = _cli(["ledger", *argv, "--owner-header", header], transport, capsys)
        assert code == 0
        assert printed == client.get(path, headers=owner).json()
    budget = client.get(base + "/budget", headers=owner).json()
    assert budget["n_trials"] >= 1
    scores = client.get(base + "/scores", headers=owner).json()["scores"]
    assert [score["id"] for score in scores] == [score_id]

    # A pinned read passes the cursor through unchanged.
    cursor = budget["cursor"]
    argv = ["ledger", "budget", program_id, "--as-of-cursor", cursor, "--owner-header", header]
    code, printed = _cli(argv, transport, capsys)
    assert code == 0 and printed["cursor"] == cursor
    assert seen[-1] == ("GET", f"{base}/budget?as_of_cursor={cursor}")

    # An unknown program is reported, not invented.
    argv = ["ledger", "budget", "rprog_" + "0" * 32, "--owner-header", header]
    code, printed = _cli(argv, transport, capsys)
    assert code == 1 and printed["status"] == 404


def test_holdout_claims_print(tmp_path, capsys):
    env, client, owner, _human = _ledger_world(tmp_path)
    header = str(env.state / "owner.header")
    transport, seen = _through(client, owner)
    project = env.project["id"]
    path = f"/projects/{project}/holdout-claims"
    argv = ["ledger", "holdout-claims", "--project-id", project, "--owner-header", header]
    code, printed = _cli(argv, transport, capsys)
    http = client.get(path, headers=owner)
    assert http.status_code == 200, http.text
    assert code == 0 and printed == http.json()
    assert printed["project_id"] == project and printed["claims"] == []

    digest = "0" * 64
    code, printed = _cli([*argv, "--partition-digest", digest], transport, capsys)
    filtered = client.get(f"{path}?partition_digest={digest}", headers=owner).json()
    assert code == 0 and printed == filtered and printed["claims"] == []
    assert seen[-1] == ("GET", f"{path}?partition_digest={digest}")


def test_plan_seals_print(tmp_path, capsys):
    env, client, owner = _world(tmp_path)
    _lock_pin(env, HERE)
    transport, _seen = _through(client, owner)
    header = str(env.state / "owner.header")
    argv = ["experiments", "plan-seals", "--project-id", env.project["id"]]
    code, printed = _cli([*argv, "--owner-header", header], transport, capsys)
    assert code == 0 and printed == client.get(_path(env), headers=owner).json()
    assert printed["seals"]


def test_split_lock_prints(tmp_path, capsys):
    from gate_evidence_fixture import GateWorld
    from test_gate_evidence_splits import _body, _lock

    world = GateWorld(tmp_path)
    lock = _lock(world, _body(["a"], ["b"]))
    transport, _seen = _through(world.client, world.headers)
    header = str(world.state / "owner.header")
    argv = ["experiments", "split-lock", lock["id"], "--owner-header", header]
    code, printed = _cli(argv, transport, capsys)
    assert code == 0 and printed == world.get(f"/split-locks/{lock['id']}")
    assert printed["membership_digest"] == lock["membership_digest"]


def test_validate_prints_the_dry_run(tmp_path, capsys):
    from test_experiment_validate_api import _state, plan

    env, client, owner = _world(tmp_path)
    before = _state(env)
    transport, seen = _through(client, owner, gets_only=False)
    header = str(env.state / "owner.header")
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(plan(title="")))
    argv = ["experiments", "validate", str(plan_file), "--owner-header", header]
    code, printed = _cli(argv, transport, capsys)
    http = client.post(
        "/experiment-definitions/validate", json={"content": plan(title="")}, headers=owner
    ).json()
    assert code == 0 and printed == http and printed["valid"] is False
    assert seen == [("POST", "/experiment-definitions/validate")]
    assert _state(env) == before


def test_historicaldata_status_prints_the_archive_status(tmp_path, capsys, monkeypatch):
    from tessera_trading_historicaldata.status import archive_status
    from tessera_trading_historicaldata.status_surfaces import main
    from test_trading_historicaldata_status import _archive

    from tessera_control import research_modules

    monkeypatch.setattr(research_modules, "module_ids", lambda: ("tessera.trading",))
    root = _archive(tmp_path)
    argv = ["historicaldata-status", str(root), "--state-dir", str(tmp_path / "state")]
    assert main(argv) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed == json.loads(json.dumps(archive_status(root)))
    assert printed["state"] == "ok"


@pytest.mark.parametrize("verb", ["programs", "budget", "scores", "holdout-claims"])
def test_ledger_verbs_are_reads(verb):
    from tessera_control.research_owner_cli import _READS

    assert ("ledger", verb) in _READS
