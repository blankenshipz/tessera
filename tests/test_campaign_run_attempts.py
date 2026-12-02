"""A completed campaign counts once on the attempt ledger, after its receipt verifies
(platform patch 3; ADR 0XXX placeholder). Synthetic fixtures only."""

from __future__ import annotations

import json

import pytest
from campaign_runner_harness import World, dump
from fastapi.testclient import TestClient
from test_attempt_ledger import _owner_actor
from test_campaign_code_receipts import _grants_to, _spec, _stage
from test_research_experiment_binding import _binding, _experiment

from tessera_control import attempt_ledger
from tessera_control.api import create_app
from tessera_control.approval_trust import DESKTOP_OWNER_LABEL
from tessera_control.attempt_ledger import (
    CAMPAIGN_RUNNER_ACTOR,
    RECEIPT_MISSING,
    AttemptLedgerRefused,
    create_program,
    enroll_experiment,
    list_entries,
    n_trials,
    record_campaign_run_attempts,
)
from tessera_control.attempt_ledger_api import CompletionRefusalListOut, CompletionRefusalOut
from tessera_control.store import _connect


@pytest.fixture
def world(tmp_path):
    world = World(tmp_path)
    _grants_to(world)
    return world


def _db(world):
    return _connect(world.env.state / "tessera.sqlite3")


def _program_enrolling(world, experiment_id, **extra):
    connection = _db(world)
    try:
        owner = _owner_actor(connection)
        program = create_program(connection, owner, name="alpha", **extra)
        enroll_experiment(connection, program.id, experiment_id, actor=owner)
        connection.commit()
        return program.id
    finally:
        connection.close()


def _attempts(world, program_id):
    connection = _db(world)
    try:
        entries = [e for e in list_entries(connection, program_id) if e.kind == "attempt"]
        return entries, n_trials(connection, program_id)
    finally:
        connection.close()


def _bound_campaign(world, experiment_id, digest):
    env = world.env
    spec = _spec(env, _stage(env)) | {"experiments": [_binding(experiment_id, digest)]}
    return world.campaign(spec)


def test_a_completed_bound_campaign_counts_once_with_its_receipt_digest(world):
    plan, (digest,) = _experiment(world.env, "plan")
    program = _program_enrolling(world, plan)
    _, before = _attempts(world, program)
    campaign = _bound_campaign(world, plan, digest)
    world.tick_all(campaign["id"])
    assert world.status(campaign["id"]) == "succeeded", dump(world, campaign["id"])
    stored = world.row(
        "SELECT receipt_digest FROM campaign_receipts WHERE campaign_id=?", campaign["id"]
    )["receipt_digest"]
    entries, after = _attempts(world, program)
    assert [(e.campaign_id, e.receipt_digest, e.experiment_id) for e in entries] == [
        (campaign["id"], stored, plan)
    ]
    assert entries[0].counts_toward_n and entries[0].created_by == CAMPAIGN_RUNNER_ACTOR
    assert after == before + 1
    # Idempotent per (campaign, receipt digest): a repeated completion hook adds nothing.
    connection = _db(world)
    try:
        assert record_campaign_run_attempts(connection, campaign["id"]) == []
        connection.commit()
    finally:
        connection.close()
    assert _attempts(world, program)[1] == after


def test_an_unbound_campaign_or_an_unenrolled_experiment_records_nothing(world):
    env = world.env
    plan, (digest,) = _experiment(env, "plan")
    other, _ = _experiment(env, "plan")
    program = _program_enrolling(world, other)
    plain = world.campaign(_spec(env, _stage(env)))
    world.tick_all(plain["id"])
    bound = _bound_campaign(world, plan, digest)
    world.tick_all(bound["id"])
    assert {world.status(plain["id"]), world.status(bound["id"])} == {"succeeded"}
    assert _attempts(world, program)[0] == []


def test_nothing_is_recorded_without_a_verified_receipt(world, monkeypatch):
    plan, (digest,) = _experiment(world.env, "plan")
    program = _program_enrolling(world, plan)
    campaign = _bound_campaign(world, plan, digest)
    # Before completion there is no receipt: the hook refuses rather than counting.
    connection = _db(world)
    try:
        with pytest.raises(AttemptLedgerRefused) as refused:
            record_campaign_run_attempts(connection, campaign["id"])
        assert refused.value.code == RECEIPT_MISSING
    finally:
        connection.close()
    # If the receipt does not verify at completion, the campaign still completes, the ledger
    # writes roll back and the refusal is an event.
    monkeypatch.setattr(attempt_ledger, "load_verified_receipt", lambda c, cid: None)
    world.tick_all(campaign["id"])
    assert world.status(campaign["id"]) == "succeeded", dump(world, campaign["id"])
    assert _attempts(world, program)[0] == []
    refusals = world.env.query(
        "SELECT payload_json FROM events WHERE event_type='campaign.attempt_ledger_refused'"
    )
    assert len(refusals) == 1 and RECEIPT_MISSING in refusals[0]["payload_json"]


# -- follow-up: outcome on every attempt, and refusals stay a health alert -------------------

SCORE = [{"name": "score", "path": "data.json", "json_pointer": "/score"}]


def _outcome_spec(world, outcome, plan, digest):
    env = world.env
    if outcome == "stopped":
        first = _stage(
            env, "s1", metrics=SCORE, stop_when=[{"metric": "score", "op": "gt", "value": 2.5}]
        )
        second = _stage(
            env,
            "s2",
            inputs=[{"kind": "stage", "name": "up", "stage": "s1", "outputs": ["result"]}],
        )
        stages = (first, second)
    else:
        stages = (_stage(env),)
    return _spec(env, *stages) | {"experiments": [_binding(plan, digest)]}


@pytest.mark.parametrize(
    ("outcome", "stages_run"),
    [("succeeded", 1), ("failed", 1), ("stopped", 1), ("cancelled", 0)],
)
def test_every_outcome_counts_with_its_status_and_stages_run(world, outcome, stages_run):
    plan, (digest,) = _experiment(world.env, "plan")
    program = _program_enrolling(world, plan)
    _, before = _attempts(world, program)
    if outcome == "failed":
        world.scenarios = [(1, {"data.json": json.dumps({"score": 3})})]
    campaign = world.campaign(_outcome_spec(world, outcome, plan, digest))
    if outcome == "cancelled":
        world.cancel(campaign)
    world.tick_all(campaign["id"])
    assert world.status(campaign["id"]) == outcome, dump(world, campaign["id"])
    stored = world.row(
        "SELECT receipt_digest FROM campaign_receipts WHERE campaign_id=?", campaign["id"]
    )["receipt_digest"]
    entries, after = _attempts(world, program)
    assert len(entries) == 1 and after == before + 1
    (entry,) = entries
    assert entry.counts_toward_n and entry.receipt_digest == stored
    assert (entry.payload["status"], entry.payload["stages_run"]) == (outcome, stages_run)
    assert entry.payload["source"] == "campaign_completion"
    # Still idempotent per (campaign, receipt digest), whatever the outcome.
    connection = _db(world)
    try:
        assert record_campaign_run_attempts(connection, campaign["id"]) == []
        connection.commit()
    finally:
        connection.close()
    assert _attempts(world, program)[1] == after


def _client(world):
    state = world.env.state
    client = TestClient(create_app(state), raise_server_exceptions=False)
    name, value = (state / "owner.header").read_text().strip().split(": ", 1)
    return client, {name: value, "X-Tessera-Automation": DESKTOP_OWNER_LABEL}


def _health(client, owner):
    response = client.get("/operator/health", headers=owner)
    assert response.status_code == 200, response.text
    body = response.json()
    return [a["code"] for a in body["alerts"]], body["attempt_ledger"]


def _refused_campaign(world, monkeypatch):
    plan, (digest,) = _experiment(world.env, "plan")
    program = _program_enrolling(world, plan)
    campaign = _bound_campaign(world, plan, digest)
    with monkeypatch.context() as patch:
        patch.setattr(attempt_ledger, "load_verified_receipt", lambda c, cid: None)
        world.tick_all(campaign["id"])
    assert world.status(campaign["id"]) == "succeeded", dump(world, campaign["id"])
    return campaign["id"], program


def test_a_refusal_raises_a_health_alert_until_acknowledged(world, monkeypatch):
    client, owner = _client(world)
    codes, section = _health(client, owner)
    assert "attempt_ledger_refused" not in codes and section["open_refusal_count"] == 0
    campaign_id, program = _refused_campaign(world, monkeypatch)
    # The campaign completed, nothing was counted, the event is there and the alert is up.
    assert _attempts(world, program)[0] == []
    assert len(world.events_of("campaign.attempt_ledger_refused")) == 1
    codes, section = _health(client, owner)
    assert "attempt_ledger_refused" in codes
    assert section == {"open_refusal_count": 1, "open_campaign_ids": [campaign_id]}
    # It stays raised: nothing else closes it (another health read, another runner tick).
    world.runner.tick()
    assert "attempt_ledger_refused" in _health(client, owner)[0]
    listed = client.get("/operator/attempt-ledger-refusals", headers=owner).json()
    listed = CompletionRefusalListOut.model_validate(listed).model_dump()["refusals"]
    assert [(r["campaign_id"], r["state"], r["code"]) for r in listed] == [
        (campaign_id, "open", "receipt_missing")
    ]
    path = f"/operator/attempt-ledger-refusals/{campaign_id}/acknowledge"
    # A note is required; the owner acknowledges and the alert clears.
    assert client.post(path, headers=owner | {"Idempotency-Key": "a0"}, json={}).status_code == 422
    acked = client.post(path, headers=owner | {"Idempotency-Key": "a1"}, json={"note": "seen"})
    assert acked.status_code == 200, acked.text
    assert acked.json()["state"] == "acknowledged" and acked.json()["note"] == "seen"
    codes, section = _health(client, owner)
    assert "attempt_ledger_refused" not in codes and section["open_refusal_count"] == 0
    # Acknowledging does not count the attempt.
    assert _attempts(world, program)[0] == []


def test_a_repair_counts_the_attempt_and_clears_the_alert(world, monkeypatch):
    client, owner = _client(world)
    campaign_id, program = _refused_campaign(world, monkeypatch)
    path = f"/operator/attempt-ledger-refusals/{campaign_id}/repair"
    # A repair the ledger refuses again is a 409 and the alert stays.
    with monkeypatch.context() as patch:
        patch.setattr(attempt_ledger, "load_verified_receipt", lambda c, cid: None)
        again = client.post(path, headers=owner | {"Idempotency-Key": "r0"})
    assert again.status_code == 409 and again.json()["code"] == "receipt_missing"
    assert "attempt_ledger_refused" in _health(client, owner)[0]
    repaired = client.post(path, headers=owner | {"Idempotency-Key": "r1"})
    assert repaired.status_code == 200, repaired.text
    assert repaired.json()["state"] == "repaired"
    entries, _ = _attempts(world, program)
    assert [(e.campaign_id, e.payload["status"], e.payload["stages_run"]) for e in entries] == [
        (campaign_id, "succeeded", 1)
    ]
    assert "attempt_ledger_refused" not in _health(client, owner)[0]
    # A repaired refusal is closed: repairing or acknowledging it again is a conflict.
    closed = client.post(path, headers=owner | {"Idempotency-Key": "r2"})
    assert (closed.status_code, closed.json()["code"]) == (409, "refusal_not_open")
    CompletionRefusalOut.model_validate(repaired.json())
    ack = f"/operator/attempt-ledger-refusals/{campaign_id}/acknowledge"
    late = client.post(ack, headers=owner | {"Idempotency-Key": "r3"}, json={"note": "late"})
    assert (late.status_code, late.json()["code"]) == (409, "refusal_not_open")
    # Owner only: an agent, even one that reads attempt programs, is refused.
    world.env.agent(["experiments:read"], name="reader")
    agent = {
        "Authorization": "Bearer synthetic-reader-token-" + "x" * 30,
        "X-Agent-Destination": "planner.local",
    }
    denied = client.get("/operator/attempt-ledger-refusals", headers=agent)
    assert (denied.status_code, denied.json()["code"]) == (403, "forbidden")
    assert client.post(path, headers=agent | {"Idempotency-Key": "r4"}).status_code == 403
