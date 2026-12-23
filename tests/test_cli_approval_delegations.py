"""`tessera delegations` against the real control API (see ``test_cli_campaign_ops.ControlCli``)."""

from __future__ import annotations

import json

import pytest
from campaign_fixture import Env
from test_approval_delegations import later, terms
from test_cli_campaign_ops import ControlCli


@pytest.fixture
def control(tmp_path, monkeypatch, capsys):
    env = Env(tmp_path)
    return env, ControlCli(env.state, monkeypatch, capsys)


@pytest.fixture
def terms_file(tmp_path):
    path = tmp_path / "terms.json"
    path.write_text(json.dumps(terms()))
    return str(path)


def _create(env, control, terms_file, *extra):
    return control.ok(
        "delegations", "create", "--project-id", env.project["id"], "--terms", terms_file,
        "--expires-at", later(), *extra,
    )  # fmt: skip


def test_a_delegation_is_created_read_and_revoked(control, terms_file):
    env, control = control
    project = env.project["id"]
    record = _create(env, control, terms_file, "--idempotency-key", "sign-1")
    sent = control.sent
    assert (sent.method, sent.path) == ("POST", f"/projects/{project}/approval-delegations")
    assert sent.body["terms"] == terms() and set(sent.body) == {"terms", "expires_at"}
    assert sent.headers["idempotency-key"] == "sign-1"
    assert sent.headers["x-tessera-automation"] == "tessera-cli:delegations-create"
    assert (record["status"], record["decision_class"]) == ("active", "owner_automation_labelled")

    shown = control.ok("delegations", "show", record["id"])
    assert control.sent.path == f"/approval-delegations/{record['id']}"
    assert shown["terms_digest"] == record["terms_digest"]

    listing = ("delegations", "list", "--project-id", project)
    assert [d["id"] for d in control.ok(*listing)["approval_delegations"]] == [record["id"]]
    assert control.sent.query == {"offset": ["0"], "limit": ["50"]}
    assert "x-tessera-automation" not in control.sent.headers
    empty = control.ok(*listing, "--status", "revoked", "--offset", "0", "--limit", "5")
    assert empty["approval_delegations"] == []
    assert control.sent.query == {"status": ["revoked"], "offset": ["0"], "limit": ["5"]}

    revoke = ("delegations", "revoke", record["id"], "--expected-revision")
    control.refused(409, *revoke, "9")
    code, revoked, err = control.run(*revoke, "1")
    assert (code, revoked["status"]) == (0, "revoked")
    assert (control.sent.method, control.sent.path, control.sent.body) == (
        "POST",
        f"/approval-delegations/{record['id']}/revoke",
        {"expected_revision": 1},
    )
    assert f"idempotency-key: {control.sent.headers['idempotency-key']}" in err


def test_pending_and_unattended_authority_are_reads(control, terms_file):
    env, control = control
    record = _create(env, control, terms_file)
    waiting = env.submit()
    env.approved()  # decided already: not listed
    pending = control.ok("delegations", "pending", record["id"], "--offset", "0", "--limit", "7")
    assert control.sent.path == f"/approval-delegations/{record['id']}/pending-campaigns"
    assert control.sent.query == {"offset": ["0"], "limit": ["7"]}
    assert [c["campaign_id"] for c in pending["campaigns"]] == [waiting["id"]]
    project = env.project["id"]
    authority = control.ok("delegations", "unattended-authority", "--project-id", project)
    assert control.sent.path == f"/projects/{project}/unattended-authority"
    assert record["id"] in json.dumps(authority["delegations"])
    assert {r.method for r in control.requests[1:]} == {"GET"}


def test_refusals_are_relayed_with_exit_code_one(control, terms_file):
    env, control = control
    control.refused(404, "delegations", "show", "deleg_missing")
    control.refused(404, "delegations", "pending", "deleg/../missing")
    assert control.sent.path == "/approval-delegations/deleg%2F..%2Fmissing/pending-campaigns"
    control.refused(404, "delegations", "unattended-authority", "--project-id", "none")
    control.refused(422, "delegations", "list", "--project-id", "p",
                    "--limit", "0")  # fmt: skip
    code, out, _ = control.run(
        "delegations", "create", "--project-id", env.project["id"], "--terms", terms_file,
        "--expires-at", "tomorrow",
    )  # fmt: skip
    assert code == 1 and 400 <= out["status"] < 500


def test_an_unusable_terms_file_is_a_usage_error_without_a_call(control, tmp_path):
    _, control = control
    path = tmp_path / "bad.json"
    base = ("delegations", "create", "--project-id", "p", "--expires-at", later())
    for content in (None, "[]", "{"):
        if content is not None:
            path.write_text(content)
        code, out, err = control.run(*base, "--terms", str(path))
        assert (code, out, control.requests) == (2, None, []), content
        assert json.loads(err)["error"].startswith("Invalid arguments: ")


def test_local_failures_send_nothing_or_say_what_failed(control):
    _, control = control
    argv = ("delegations", "revoke", "deleg_1", "--expected-revision", "1")
    code, _, err = control.run(*argv, "--automation-label", " padded")
    assert (code, control.requests) == (2, []) and "padded" not in err
    code, _, err = control.run(*argv, "--control-url", "http://example.com:80")
    assert (code, control.requests) == (1, []) and "loopback" in err
    control.failure = ConnectionRefusedError()
    code, out, err = control.run(*argv, "--idempotency-key", "k")
    assert (code, out, json.loads(err)["kind"]) == (1, None, "refused")
    with pytest.raises(SystemExit) as missing:
        control.run("delegations", "revoke", "deleg_1")
    assert missing.value.code == 2
