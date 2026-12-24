"""Delegation guidance on the approver's output, end to end to the owner's list, and in the docs."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_delegated_approver import (  # noqa: F401 - fixtures
    SCOPES,
    Cli,
    _delegation,
    _expire,
    _headers,
    _revoke,
    _status,
    _submit,
    cli,
    submitted,
    world,
)

from tessera_agent import delegated_approver as da
from tessera_control.delegation_guidance import explain, known_codes

DOCS = Path(__file__).resolve().parents[1] / "docs"
NEXT_STEP = "tessera-approver: next step: "


def _printed(capsys):
    return json.loads(capsys.readouterr().out.splitlines()[-1])


def test_status_without_health_says_what_to_do(cli, capsys):  # noqa: F811 - fixture
    assert not cli.state.exists()
    assert cli("status") == 1
    assert _printed(capsys) == {"state": "unknown", "guidance": [explain("health_missing")]}


def test_a_healthy_status_has_no_guidance_and_keeps_its_keys(cli, capsys):  # noqa: F811
    assert cli("once") == 0
    capsys.readouterr()
    assert cli("status") == 0
    shown = _printed(capsys)
    health = json.loads((cli.state / da.HEALTH_FILE).read_text())
    assert "guidance" not in health  # only the printed status has it
    assert shown == {**health, "fresh": True, "guidance": []}
    reports = [s[2]["status"] for s in cli.wire.sent if s[1].endswith("/reports")]
    assert reports and all("guidance" not in status for status in reports)


def test_a_stale_or_stopped_status_is_explained(cli, capsys):  # noqa: F811 - fixture
    assert cli("once") == 0
    path = cli.state / da.HEALTH_FILE
    health = json.loads(path.read_text())
    path.write_text(json.dumps({**health, "tick_at": 0}))
    capsys.readouterr()
    assert cli("status") == 1
    shown = _printed(capsys)
    assert shown["fresh"] is False
    assert [g["code"] for g in shown["guidance"]] == ["health_stale"]

    serving = dict.fromkeys(health["serving"], "paused")
    path.write_text(json.dumps({**health, "state": "paused", "serving": serving}))
    assert cli("status") == 1
    assert _printed(capsys)["guidance"] == [explain("paused")]


def test_status_never_sends_an_unknown_code_to_the_owner(cli, capsys):  # noqa: F811 - fixture
    assert cli("once") == 0
    path = cli.state / da.HEALTH_FILE
    health = json.loads(path.read_text())
    serving = dict.fromkeys(health["serving"], "http_503")
    written = {**health, "state": "unavailable", "code": "http_503", "serving": serving}
    path.write_text(json.dumps(written))
    capsys.readouterr()
    assert cli("status") == 1
    shown = _printed(capsys)
    (entry,) = shown.pop("guidance")
    assert shown == {**written, "fresh": True}
    assert set(entry) == set(explain("http_503"))
    assert (entry["code"], entry["known"], entry["who"]) == ("http_503", False, "operator")
    text = (entry["meaning"] + entry["next_step"]).lower()
    assert not any(
        word in text for word in ("escalation", "owner", "campaign", "approve", "cancel")
    )
    assert "asks again by itself" in text


def test_a_refused_start_prints_the_next_step_for_known_codes_only(cli, capsys):  # noqa: F811
    secret = "synthetic-secret-value"
    assert cli("once", environment={**cli.environment, "TESSERA_APPROVER_TOKEN": secret}) == 78
    printed = capsys.readouterr()
    assert printed.err.splitlines() == [
        "tessera-approver: start refused (credential_in_environment)",
        NEXT_STEP + explain("credential_in_environment")["next_step"],
    ]
    assert secret not in printed.out + printed.err
    assert cli.token.read_text() not in printed.out + printed.err

    assert cli("once", environment={}) == 78
    code = "missing_manager_credential_directory"
    assert capsys.readouterr().err.splitlines() == [
        f"tessera-approver: start refused ({code})",
        NEXT_STEP + explain(code)["next_step"],
    ]

    token = cli.token.read_text()
    cli.token.write_text("not a token")
    assert cli("once") == 78
    cli.token.write_text(token)
    code = "invalid_runtime_credential"
    assert not explain(code)["known"]
    assert capsys.readouterr().err == f"tessera-approver: start refused ({code})\n"

    class Down:
        def request(self, *_, **__):
            raise ConnectionRefusedError

    assert cli("once", transport=lambda *_: Down()) == 75
    assert capsys.readouterr().err.splitlines() == [
        "tessera-approver: control_unreachable",
        NEXT_STEP + explain("control_unreachable")["next_step"],
    ]


@pytest.mark.parametrize(
    ("end", "state"), [(None, "active"), (_revoke, "revoked"), (_expire, "expired")]
)
def test_check_explains_a_delegation_that_ended(
    cli,  # noqa: F811 - fixture
    submitted,  # noqa: F811 - fixture
    capsys,
    end,
    state,
):
    delegation = submitted[0]
    if end is not None:
        end(cli.world, delegation)
    assert cli("check") == (0 if state == "active" else 1)
    expected = [] if state == "active" else [explain(f"delegation_{state}")]
    assert _printed(capsys) == {
        "credential": "ok",
        "delegations": {delegation: state},
        "guidance": expected,
    }


def test_check_explains_other_states():
    found = da._check_guidance({"a": "not_found", "b": None, "c": "active", "d": "not_found"})
    assert found == [explain("not_found"), explain("delegation_not_active")]


def test_an_escalation_reaches_the_owner_with_guidance(world, tmp_path, capsys):  # noqa: F811
    delegation = _delegation(world, per_run=9)
    _, agent = _headers(world, "submitter", ["campaign:submit", "campaign:read", *SCOPES])
    campaign = _submit(world, agent, "agent-run-1", cap=10)["id"]
    approver = Cli(world, tmp_path, delegation)
    assert approver("once") == 0
    assert _printed(capsys)["acted"] == [{"campaign_id": campaign, "result": "escalated"}]
    assert _status(world, campaign) == "submitted"  # nothing was approved

    path = f"/projects/{world.project_id}/delegation-escalations?explain=true"
    status, _, body = world.owner_transport().request("GET", path, None, None)
    assert status == 200
    (item,) = body["escalations"]
    assert (item["campaign_id"], item["reasons"]) == (campaign, ["per_run_cap_exceeded"])
    assert item["guidance"] == [explain("per_run_cap_exceeded")]
    assert item["guidance"][0]["who"] == "owner"


def test_the_docs_match_the_catalog():
    page = (DOCS / "delegation-troubleshooting.md").read_text(encoding="utf-8")
    rows, sections, heading = page.splitlines(), {}, ""
    for row in rows:
        heading = row if row.startswith("#") else heading
        sections[row] = heading
    for code in known_codes():
        entry = explain(code)
        assert "`" not in entry["meaning"] + entry["next_step"]  # plain text for terminals
        end = f"| {entry['meaning']} | {entry['next_step']} |"
        found = [r for r in rows if r.startswith(f"| `{code}` |") and r.endswith(end)]
        assert len(found) == 1, code
        if sections[found[0]] == "## The approver service":
            assert found[0] == f"| `{code}` | {entry['who']} {end}", code
        else:
            assert sections[found[0]] == f"### The {entry['who']} acts", code
            assert found[0] == f"| `{code}` {end}", code
    guide = (DOCS / "delegated-approver.md").read_text(encoding="utf-8")
    for verb in ("escalations", "decisions", "explain"):
        assert f"| `{verb}` |" in guide
    assert "(delegation-troubleshooting.md)" in guide
