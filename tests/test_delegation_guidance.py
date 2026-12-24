"""Guidance for delegation reason codes: the catalog, the 409 body, the escalation list, the CLI."""

from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path

import pytest
from campaign_fixture import Env
from test_approval_delegations import later, terms
from test_cli_campaign_ops import ControlCli
from test_delegated_decisions import _terms
from test_delegated_decisions_api import agent_headers, api, approve  # noqa: F401 - fixture

from tessera_control import delegation_rules
from tessera_control.approval_delegations_cli import add_delegations_commands, run_delegations
from tessera_control.delegation_guidance import (
    CODE,
    MAX_EXPLAINED,
    WHO,
    explain,
    explain_reasons,
    known_codes,
    with_guidance,
)

KEYS = {"code", "known", "who", "meaning", "next_step"}
APPROVAL_FUNCTIONS = {
    "_launch_plan_reasons",
    "_delegation_reasons",
    "_not_before_reasons",
    "_creator_reasons",
    "_scope_reasons",
    "_program_reasons",
    "_evaluate_approval",
}


@pytest.fixture
def control(tmp_path, monkeypatch, capsys):
    env = Env(tmp_path)
    return env, ControlCli(env.state, monkeypatch, capsys)


@pytest.mark.parametrize("code", known_codes())
def test_every_entry_is_complete(code):
    entry = explain(code)
    assert set(entry) == KEYS and entry["code"] == code and entry["known"] is True
    assert CODE.match(code) and entry["who"] in WHO
    assert 0 < len(entry["meaning"]) <= 200 and 0 < len(entry["next_step"]) <= 200


def test_unknown_and_unreadable_codes_fall_back():
    unknown = explain("zzz_new")
    assert set(unknown) == KEYS
    assert (unknown["code"], unknown["known"], unknown["who"]) == ("zzz_new", False, "owner")
    for value in ("Bearer abc", "ceiling_exceeded\n", "", 7, None, ["ceiling_exceeded"]):
        entry = explain(value)
        assert (entry["code"], entry["known"]) == ("unreadable_reason", False)
    assert explain_reasons("x") == [] and explain_reasons(None) == []
    ordered = explain_reasons(["wrong_org", "ceiling_exceeded", "wrong_org", "Bearer abc", 7])
    assert [e["code"] for e in ordered] == ["wrong_org", "ceiling_exceeded", "unreadable_reason"]
    assert len(explain_reasons([f"code_{n}" for n in range(50)])) == MAX_EXPLAINED == 20
    assert with_guidance({"id": "x"}) == {"id": "x", "guidance": []}


def _strings(node: ast.AST) -> set[str]:
    return {
        item.value
        for item in ast.walk(node)
        if isinstance(item, ast.Constant) and isinstance(item.value, str)
    }


def test_every_approval_reason_has_guidance():
    tree = ast.parse(Path(delegation_rules.__file__).read_text(encoding="utf-8"))
    functions = {
        node.name: node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in APPROVAL_FUNCTIONS
    }
    assert set(functions) == APPROVAL_FUNCTIONS
    emitted: set[str] = set()
    for function in functions.values():
        for node in ast.walk(function):
            if isinstance(node, ast.Return) and isinstance(node.value, ast.List):
                emitted |= _strings(node.value)
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "append"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "reasons"
            ):
                emitted |= _strings(node)
    assert len(emitted) >= 15
    assert emitted <= set(known_codes())


def test_the_409_names_guidance_for_each_reason(api):  # noqa: F811 - fixture
    world, client = api
    delegation = world.create(terms=_terms(per_run=5))
    refused = approve(client, agent_headers(world), world.campaign(cap=10), delegation)
    assert refused.status_code == 409
    body = refused.json()
    assert set(body) == {
        "detail", "outside_delegation", "reasons", "escalated_to", "escalation_recorded",
        "guidance",
    }  # fmt: skip
    assert [g["code"] for g in body["guidance"]] == body["reasons"]
    (cap,) = [g for g in body["guidance"] if g["code"] == "per_run_cap_exceeded"]
    assert cap["known"] is True and cap["who"] == "owner"


def test_a_gate_refusal_does_not_speak_of_campaign_approval(api):  # noqa: F811 - fixture
    world, client = api
    delegation, campaign, headers = world.create(), world.campaign(), agent_headers(world)
    approved = approve(client, headers, campaign, delegation)
    assert approved.status_code == 200, approved.text
    refused = client.post(
        f"/campaigns/{campaign['id']}/delegated-gate-decision",
        json={
            "delegation_id": delegation["id"],
            "rule": "primary",
            "expected_revision": approved.json()["revision"],
        },
        headers={**headers, "Idempotency-Key": "gate-1"},
    )
    assert refused.status_code == 409, refused.text
    guidance = {g["code"]: g for g in refused.json()["guidance"]}
    assert set(guidance) == {"campaign_not_finished"}
    assert guidance["campaign_not_finished"]["who"] == "caller"
    assert "when the campaign has finished" in guidance["campaign_not_finished"]["next_step"]
    # The shared texts and the fallback also reach refusals that are not campaign approvals.
    shared = [
        explain(c) for c in ("delegation_revoked", "delegation_expired", "rule_unknown", "zzz_new")
    ]
    for entry in [*guidance.values(), *shared]:
        text = (entry["meaning"] + entry["next_step"]).lower()
        assert "approve th" not in text and "cancel" not in text


def test_escalations_explain_only_when_asked(api):  # noqa: F811 - fixture
    world, client = api
    delegation = world.create(terms=_terms(per_run=5))
    headers = agent_headers(world)
    assert approve(client, headers, world.campaign(cap=10), delegation).status_code == 409
    path = f"/projects/{world.project}/delegation-escalations"
    plain = client.get(path, headers=headers).json()["escalations"]
    assert plain and all("guidance" not in item for item in plain)
    explained = client.get(path, params={"explain": "true"}, headers=headers).json()["escalations"]
    assert [{k: v for k, v in item.items() if k != "guidance"} for item in explained] == plain
    for item in explained:
        assert [g["code"] for g in item["guidance"]] == item["reasons"]


def test_the_cli_reads_escalations_and_decisions(control, tmp_path):
    env, control = control
    project = env.project["id"]
    listing = ("delegations", "escalations", "--project-id", project)
    assert control.ok(*listing) == {"escalations": []}
    assert (control.sent.method, control.sent.path) == (
        "GET",
        f"/projects/{project}/delegation-escalations",
    )
    assert control.sent.query == {"offset": ["0"], "limit": ["50"]}
    control.ok(*listing, "--explain", "--limit", "7")
    assert control.sent.query == {"offset": ["0"], "limit": ["7"], "explain": ["true"]}
    control.refused(404, "delegations", "escalations", "--project-id", "none")

    path = tmp_path / "terms.json"
    path.write_text(json.dumps(terms()))
    record = control.ok(
        "delegations", "create", "--project-id", project, "--terms", str(path),
        "--expires-at", later(),
    )  # fmt: skip
    control.ok("delegations", "decisions", record["id"])
    assert (control.sent.method, control.sent.path) == (
        "GET",
        f"/approval-delegations/{record['id']}/decisions",
    )
    assert control.sent.query == {"offset": ["0"], "limit": ["50"]}
    control.refused(404, "delegations", "decisions", "deleg_missing")


def test_explain_is_local(capsys):
    parser = argparse.ArgumentParser()
    add_delegations_commands(parser.add_subparsers(dest="command"))

    def no_transport(*args, **kwargs):
        raise AssertionError("explain must not call the control service")

    def run(*argv):
        arguments = parser.parse_args(["delegations", "explain", *argv])
        code = run_delegations(arguments, no_transport)
        captured = capsys.readouterr()
        return code, json.loads(captured.out) if captured.out else None, captured.err

    assert run("ceiling_exceeded") == (0, {"guidance": [explain("ceiling_exceeded")]}, "")
    code, out, _ = run("nope_x", "ceiling_exceeded")
    assert code == 1 and [g["known"] for g in out["guidance"]] == [False, True]
    code, out, _ = run("--list")
    assert code == 0 and out == {"codes": list(known_codes())}
    assert "ceiling_exceeded" in out["codes"]
    code, out, err = run()
    assert (code, out) == (2, None) and "--list" in json.loads(err)["error"]
