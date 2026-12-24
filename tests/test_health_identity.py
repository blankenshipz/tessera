"""``/health/ready`` says which control plane answered, and never the state directory path."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import string

import pytest
from fastapi.testclient import TestClient

from tessera_control.api import create_app
from tessera_control.migrations import LATEST_SCHEMA_VERSION
from tessera_control.store import initialize_state

DIRECTORY = "private-state-name"
IDENTITY = ("instance_id", "schema_version", "state_dir_digest")


def make_state(parent):
    parent.mkdir(exist_ok=True)
    state = parent / DIRECTORY
    initialize_state(state)
    return state


@pytest.fixture
def state(tmp_path):
    return make_state(tmp_path / "one")


def ready(state, status=200):
    response = TestClient(create_app(state)).get("/health/ready")
    assert response.status_code == status
    assert_no_path(response, state)
    return response.json()


def assert_no_path(response, state):
    shown = response.text + str(dict(response.headers))
    assert str(state) not in shown and str(state.resolve()) not in shown
    assert state.name not in shown and state.parent.name + "/" not in shown
    assert "sqlite" not in shown


def execute(state, *statements):
    connection = sqlite3.connect(state / "tessera.sqlite3")
    with connection:
        for statement in statements:
            connection.execute(statement)
    connection.close()


def stored_incarnation(state):
    connection = sqlite3.connect(state / "tessera.sqlite3")
    try:
        return connection.execute("SELECT incarnation FROM control_recovery").fetchone()[0]
    finally:
        connection.close()


def test_health_keeps_its_exact_bytes(state):
    response = TestClient(create_app(state)).get("/health")
    assert response.status_code == 200
    assert response.content == b'{"status":"ok"}'
    assert response.json() == {"status": "ok"}


def test_ready_adds_the_identity_and_keeps_the_existing_fields(state):
    body = ready(state)
    assert set(body) == {
        "status",
        "reason",
        "backend_identity",
        "deployment_profile",
        "public_origin",
        *IDENTITY,
    }
    assert body["status"] == "ready" and body["reason"] is None
    assert body["schema_version"] == LATEST_SCHEMA_VERSION


def test_instance_id_is_the_stores_identity_and_is_stable(state):
    client = TestClient(create_app(state))
    first, second = (client.get("/health/ready").json() for _ in range(2))
    restarted = ready(state)
    assert first == second == restarted
    raw = stored_incarnation(state)
    assert first["instance_id"] == hashlib.sha256(raw.encode()).hexdigest()[:24]
    assert first["instance_id"] == first["backend_identity"]
    # The raw incarnation is only served to an authenticated caller.
    assert raw not in client.get("/health/ready").text


def test_two_control_planes_differ_even_with_the_same_directory_name(tmp_path, state):
    here, there = ready(state), ready(make_state(tmp_path / "two"))
    assert here["instance_id"] != there["instance_id"]
    assert here["state_dir_digest"] != there["state_dir_digest"]


def test_digest_is_the_sha256_of_the_resolved_path(state, monkeypatch):
    digest = ready(state)["state_dir_digest"]
    assert digest == hashlib.sha256(str(state.resolve()).encode()).hexdigest()
    assert len(digest) == 64 and set(digest) <= set(string.hexdigits.lower())
    # Another spelling of the same directory gives the same digest, also after a later chdir.
    monkeypatch.chdir(state.parent)
    client = TestClient(create_app(type(state)(DIRECTORY)))
    monkeypatch.chdir(state.parent.parent)
    assert client.get("/health/ready").json()["state_dir_digest"] == digest


def test_schema_mismatch_reports_the_stored_schema_without_the_path(state):
    before = ready(state)
    execute(state, "UPDATE schema_meta SET schema_version=42 WHERE singleton=1")
    app = create_app(state)
    assert app.state.store is None
    response = TestClient(app).get("/health/ready")
    assert response.status_code == 503
    assert_no_path(response, state)
    body = response.json()
    assert body["reason"] == "schema_mismatch" and body["backend_identity"] is None
    assert body["schema_version"] == 42
    assert {k: body[k] for k in ("instance_id", "state_dir_digest")} == {
        k: before[k] for k in ("instance_id", "state_dir_digest")
    }
    assert TestClient(app).get("/health").json() == {"status": "ok"}


def test_a_schema_without_recovery_records_reports_no_version_and_no_path(state):
    execute(
        state,
        "UPDATE schema_meta SET schema_version=1 WHERE singleton=1",
        "DROP TABLE control_recovery",
    )
    # Such a database is refused by the probe itself, so nothing of it is reported.
    body = ready(state, 503)
    assert body["reason"] == "state_unavailable"
    assert body["instance_id"] is None and body["schema_version"] is None


@pytest.mark.parametrize("stored", ["'not-a-version'", "X'00ff'", "1.5"])
def test_a_stored_version_that_is_not_an_integer_is_not_published(state, stored):
    # Corrupted under a running app: a new one would refuse to start.
    client = TestClient(create_app(state))
    execute(state, f"UPDATE schema_meta SET schema_version={stored} WHERE singleton=1")
    response = client.get("/health/ready")
    assert response.status_code == 503
    assert_no_path(response, state)
    assert response.json()["schema_version"] is None


def test_a_held_restore_keeps_its_identity(state):
    client = TestClient(create_app(state))
    before = client.get("/health/ready").json()
    execute(state, "UPDATE control_recovery SET state='held_restore' WHERE singleton=1")
    response = client.get("/health/ready")
    assert response.status_code == 503
    assert_no_path(response, state)
    body = response.json()
    assert body["reason"] == "recovery_hold"
    assert {k: body[k] for k in IDENTITY} == {k: before[k] for k in IDENTITY}


def test_unreadable_state_is_unknown_and_shows_no_path(state):
    client = TestClient(create_app(state))
    digest = client.get("/health/ready").json()["state_dir_digest"]
    os.rename(state / "tessera.sqlite3", state / "moved.sqlite3")
    response = client.get("/health/ready")
    assert response.status_code == 503
    assert_no_path(response, state)
    body = response.json()
    assert body["reason"] == "state_unavailable"
    assert body["instance_id"] is None and body["schema_version"] is None
    assert body["state_dir_digest"] == digest
    # The probe is read-only: it does not create the missing database.
    assert not (state / "tessera.sqlite3").exists()
