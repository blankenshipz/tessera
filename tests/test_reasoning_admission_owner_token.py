"""The host owner token admits the reasoning service (ADR 0163, amendment).

The root owner credential (kind ``local_owner``) may record an admission next to a person's
``human_session``; the record says which of the two it was. Agent, worker, smoke-approver,
delegated, expired, revoked and unauthenticated callers are still refused and record nothing.
Synthetic only: the in-process control plane, temporary state, no network, no keys.

The module runs with ``real_owner_trust`` so the owner token carries no test automation label and
the unlabelled owner class can be asserted.
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3

import pytest
from test_execution import _owner, _worker
from test_reasoning_admission_record import (
    CAPS,
    DESTINATION,
    Chown,
    World,
    header_file,
    later,
    parse,
    transport_for,
    write_profile,
)

from tessera_agent.reasoning_admission import marker_bytes, parse_marker
from tessera_agent.reasoning_admit_cli import run_admit, run_revoke
from tessera_control import reasoning_admissions, smoke_credentials
from tessera_control.approval_trust import (
    CAMPAIGN_DELEGATION_KEY,
    DELEGATED_ACTOR_KEY,
    OWNER_DELEGATION_KEY,
)
from tessera_control.reasoning_admissions import RECORDED, ReasoningAdmissionCommands
from tessera_control.store import Forbidden, canonical_digest

pytestmark = pytest.mark.real_owner_trust


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def owner_file(world):
    token = world.owner["Authorization"].removeprefix("Bearer ")
    return header_file(world, token, "owner-copy.header")


def payload(world) -> dict:
    with sqlite3.connect(world.state / "tessera.sqlite3") as db:
        (text,) = db.execute(
            "SELECT payload_json FROM events WHERE event_type=?", (RECORDED,)
        ).fetchone()
    return json.loads(text)


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# -- the control plane ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "decision_class"),
    [
        (None, "owner_unlabelled"),
        ("ops-script", "owner_automation_labelled"),
        ("desktop-owner", "owner_automation_unverified"),
    ],
)
def test_the_owner_token_admits_and_is_recorded_as_the_owner(world, label, decision_class):
    headers = world.owner | ({"X-Tessera-Automation": label} if label else {})
    response = world.admit(headers=headers)
    assert response.status_code == 201, response.text
    record = response.json()
    owner = _owner(world.state)
    assert record["admitted_credential_kind"] == "local_owner"
    assert record["decision_class"] == decision_class
    assert record["admitted_by_principal_id"] == owner["id"]
    assert record["admitted_credential_id"] == owner["credential_id"]
    assert record["integrity"] and record["state"] == "active"
    stored = payload(world)
    assert stored["credential_kind"] == "local_owner"
    assert stored["automation"] is bool(label) and stored.get("automation_label") == label
    # The attribution is not a new signed field: digests of existing records are unaffected.
    assert "admitted_credential_kind" not in stored["record"]
    base = f"/projects/{world.project}/reasoning-admissions"
    assert world.client.get(f"{base}/{record['id']}", headers=world.owner).json() == record
    listed = world.client.get(base, headers=world.person).json()["reasoning_admissions"]
    assert listed == [record]
    world.write_marker(record)
    result = world.check()
    assert result["status"] == "ok" and decision_class in result["detail"], result


def test_a_person_admission_is_distinguishable_from_an_owner_one(world):
    record = world.admit().json()
    assert record["admitted_credential_kind"] == record["decision_class"] == "human_session"


@pytest.mark.parametrize(
    ("signed_class", "kind"), [("human_session", "human_session"), ("owner_unlabelled", None)]
)
def test_a_record_without_provenance_is_never_attributed_by_guess(signed_class, kind):
    admission = {"provenance": {}, "record": {"decision_class": signed_class}}
    assert reasoning_admissions._credential_kind(admission) == kind


def refused_headers(world, who: str) -> dict[str, str]:
    if who == "external_agent":
        return world.agent
    if who == "labelled_agent":
        return {**world.agent, "X-Tessera-Automation": "ops-script"}
    if who == "plain_agent":
        token = "synthetic-plain-agent-" + secrets.token_hex(16)
        world.post(
            world.owner,
            "/credentials",
            {
                "token": token,
                "kind": "agent",
                "audience": "control",
                "project_id": world.project,
                "expires_at": later(hours=3),
            },
        )
        return bearer(token)
    if who == "worker":
        _worker(world.state, _owner(world.state), world.project, "synthetic-worker-token")
        return bearer("synthetic-worker-token")
    if who == "smoke_approver":
        smoke = smoke_credentials.issue(world.state, world.project, DESTINATION)
        return bearer(smoke["approver_token"])
    if who in ("expired_session", "revoked_session"):
        column = "expires_at" if who == "expired_session" else "revoked_at"
        with sqlite3.connect(world.state / "tessera.sqlite3") as db:
            changed = db.execute(
                f"UPDATE credentials SET {column}='2020-01-01T00:00:00Z' WHERE kind=?",
                ("human_session",),
            )
            assert changed.rowcount == 1
        return world.person
    if who == "garbage":
        return bearer("not-a-token-" + secrets.token_hex(16))
    assert who == "missing"
    return {"X-Tessera-Automation": "ops-script"}


REFUSED = [
    ("external_agent", 403),
    ("labelled_agent", 403),
    ("plain_agent", 403),
    ("worker", 403),
    ("smoke_approver", 403),
    ("expired_session", 401),
    ("revoked_session", 401),
    ("garbage", 401),
    ("missing", 401),
]


@pytest.mark.parametrize(("who", "status"), REFUSED)
def test_every_other_identity_is_refused_and_records_nothing(world, who, status):
    response = world.admit(headers=refused_headers(world, who))
    assert response.status_code == status, response.text
    assert world.recorded() == 0


def test_a_human_credential_with_external_agent_scopes_is_refused_by_the_command(world):
    """The command's own check, without the route table in front of it."""
    commands = ReasoningAdmissionCommands(world.state)
    owner = _owner(world.state)
    with sqlite3.connect(world.state / "tessera.sqlite3") as db:
        db.row_factory = sqlite3.Row
        scoped = db.execute("SELECT credential_id FROM external_agent_scopes").fetchone()
        actor = {**owner, "credential_id": scoped["credential_id"]}
        with pytest.raises(Forbidden):
            commands._require_admitter(db, actor, actor)
        commands._require_admitter(db, owner, owner)


@pytest.mark.parametrize("kind", ["agent", "worker", "something_new", None])
def test_the_command_refuses_any_other_kind_even_with_the_human_role(world, kind):
    actor = {**_owner(world.state), "kind": kind}
    with sqlite3.connect(world.state / "tessera.sqlite3") as db, pytest.raises(Forbidden):
        ReasoningAdmissionCommands(world.state)._require_admitter(db, actor, actor)


@pytest.mark.parametrize(
    "marker", [CAMPAIGN_DELEGATION_KEY, DELEGATED_ACTOR_KEY, OWNER_DELEGATION_KEY]
)
@pytest.mark.parametrize("who", ["owner", "person"])
def test_a_delegated_actor_is_refused_whoever_it_acts_for(world, marker, who):
    commands = ReasoningAdmissionCommands(world.state)
    token = getattr(world, who)["Authorization"].removeprefix("Bearer ")
    plain = commands.authenticate(token)
    delegated = {**plain, marker: {"delegation_id": "deleg_x"}}
    with sqlite3.connect(world.state / "tessera.sqlite3") as db:
        # On the live actor, and on the caller's principal when the live actor lost the marker.
        for principal, live in ((plain, delegated), (delegated, plain)):
            with pytest.raises(Forbidden):
                commands._require_admitter(db, principal, live)
    if marker != CAMPAIGN_DELEGATION_KEY:  # that one is refused earlier, by the campaign hook
        body = world.body()
        with pytest.raises(Forbidden):
            commands.create_reasoning_admission(
                delegated, world.project, "key", canonical_digest(body), body
            )
    assert world.recorded() == 0


@pytest.mark.parametrize(
    "over",
    [
        {"expires_at": "2020-01-01T00:00:00Z"},
        {"expires_at": later(days=31)},
        {"expires_at": "2030-01-01T00:00:00"},
        {"caps": CAPS | {"max_cost_cents_per_call": 60}},
    ],
)
def test_the_owner_token_is_held_to_the_same_bounds(world, over):
    response = world.admit(headers=world.owner, **over)
    assert 400 <= response.status_code < 500 and response.status_code != 403, response.text
    assert world.recorded() == 0


def test_the_owner_token_cannot_admit_for_an_unknown_project(world):
    response = world.client.post(
        "/projects/proj_missing/reasoning-admissions",
        json=world.body(),
        headers={**world.owner, "Idempotency-Key": "x"},
    )
    assert response.status_code == 404 and world.recorded() == 0


# -- the command ----------------------------------------------------------------------------------


def test_owner_header_admits_writes_a_private_marker_and_revokes(world, capsys):
    write_profile(world)
    header, chown = owner_file(world), Chown()
    args = parse(world, "admit", "--owner-header", str(header), "--expires-in", "3600")
    assert run_admit(args, transport_factory=transport_for(world, []), accounts=chown) == 0
    captured = capsys.readouterr()
    token = world.owner["Authorization"].removeprefix("Bearer ")
    assert token not in captured.out + captured.err
    admission = json.loads(captured.out)["admission"]
    assert admission["admitted_credential_kind"] == "local_owner"
    assert admission["decision_class"] == "owner_unlabelled"
    assert os.lstat(world.marker).st_mode & 0o777 == 0o600
    assert [call[1:] for call in chown.calls] == [(0, 0)]
    content = world.marker.read_bytes()
    assert token.encode() not in content
    marker = parse_marker(content)
    assert marker["admission_id"] == admission["id"]
    assert marker["record_digest"] == admission["record_digest"]
    assert world.check()["status"] == "ok"
    args = parse(
        world,
        "revoke-admission",
        "--owner-header",
        str(header),
        "--project-id",
        world.project,
        "--admission-id",
        admission["id"],
    )
    assert run_revoke(args, transport_factory=transport_for(world, [])) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "revoked"
    assert not world.marker.exists()


def test_the_control_plane_decides_by_credential_kind_not_by_flag(world, capsys):
    write_profile(world)
    args = parse(world, "admit", "--session-header", str(owner_file(world)), "--expires-in", "3600")
    assert run_admit(args, transport_factory=transport_for(world, []), accounts=Chown()) == 0
    admission = json.loads(capsys.readouterr().out)["admission"]
    assert admission["admitted_credential_kind"] == "local_owner"


@pytest.mark.parametrize(
    ("who", "status"), [(who, status) for who, status in REFUSED if who != "missing"]
)
def test_owner_header_with_any_other_token_writes_no_marker(world, capsys, who, status):
    write_profile(world)
    token = refused_headers(world, who)["Authorization"].removeprefix("Bearer ")
    header = header_file(world, token, "other.header")
    args = parse(world, "admit", "--owner-header", str(header), "--expires-in", "3600")
    assert run_admit(args, transport_factory=transport_for(world, []), accounts=Chown()) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["status"] == status
    assert token not in captured.out + captured.err
    assert not world.marker.exists() and world.recorded() == 0


@pytest.mark.parametrize("action", ["admit", "revoke-admission"])
def test_exactly_one_credential_header_is_required(world, capsys, action):
    rest = (
        ["--expires-in", "3600"]
        if action == "admit"
        else ["--project-id", "p", "--admission-id", "a"]
    )
    with pytest.raises(SystemExit) as both:
        parse(world, action, "--owner-header", "a", "--session-header", "b", *rest)
    assert both.value.code == 2 and "not allowed with" in capsys.readouterr().err
    with pytest.raises(SystemExit) as neither:
        parse(world, action, *rest)
    assert neither.value.code == 2 and "is required" in capsys.readouterr().err


def test_owner_header_keeps_the_replace_and_expiry_rules(world):
    write_profile(world)
    header, calls = str(owner_file(world)), []

    def admit(*extra):
        args = parse(world, "admit", "--owner-header", header, *extra)
        return run_admit(args, transport_factory=transport_for(world, calls), accounts=Chown())

    assert admit("--expires-in", str(31 * 86_400)) == 2
    assert admit("--expires-at", "2030-01-01T00:00:00") == 2
    assert calls == [] and not world.marker.exists()
    # A recorded marker, not only a bare one, is kept unless --replace is given.
    existing = marker_bytes(world.admit().json())
    world.marker.write_bytes(existing)
    os.chmod(world.marker, 0o600)
    assert admit("--expires-in", "3600") == 2
    assert calls == [] and world.recorded() == 1 and world.marker.read_bytes() == existing
    assert admit("--expires-in", "3600", "--replace") == 0
    assert world.recorded() == 2 and world.marker.read_bytes() != existing
    assert world.check()["status"] == "ok"
