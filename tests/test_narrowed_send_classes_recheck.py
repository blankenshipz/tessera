"""A campaign stage's narrowing applies at ticket issue and at each pull, as at release.

ADR 0040 section 4: the stage's ``send_classes`` and the licence-label rule only narrow
what the deployment trust setting allows. Before the runner records the operation on the
attempt, the attempt is linked through its grant (or the release that grant delivers), so
the worker's first ticket is already narrowed. Synthetic state; no provider is contacted.
"""

from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient
from provider_trust_fixture import DERIVED
from test_campaign_models_v2 import _spec2, _stage2
from test_chunked_snapshots import _lease as _chunked_lease
from test_provider_inputs import _first_chunk, _issue, _make_private, _manifest, _operation

from tessera_control import data_class
from tessera_control.api import create_app
from tessera_control.provider_trust import install_policy, policy_from_document

INVALID = {"detail": "Provider input ticket is not valid.", "code": "unauthorized"}
NOW = "2026-01-01T00:00:00Z"


@pytest.fixture
def salad(tmp_path, monkeypatch):
    """A provider-input operation whose route targets Salad (third-party compute)."""
    state, owner, project, worker, snapshot, grant, lease = _chunked_lease(tmp_path)
    client = TestClient(create_app(state))
    op = _operation(state, worker, lease)  # recorded public with evidence
    monkeypatch.setattr(
        data_class, "route_target_for_operation", lambda _c, _org, _op: "salad_container"
    )
    return state, owner, project, worker, snapshot, grant, lease, client, op


def _link_campaign(state, owner, project, snapshot, grant, *, send_classes, by="grant"):
    """Record the campaign attempt as the runner does before the worker's first ticket: the
    grant (or only the release, as after a crash before the grant was recorded), not yet
    the operation id."""
    extra = {} if send_classes is None else {"send_classes": send_classes}
    source = {
        "kind": "snapshot",
        "name": "data",
        "snapshot_id": snapshot["id"],
        "digest": snapshot["digest"],
        "data_class": "public",
    }
    spec = _spec2(_stage2("s1", source, **extra))
    with sqlite3.connect(state / "tessera.sqlite3") as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute(
            """INSERT INTO campaigns (id, org_id, project_id, spec_json, spec_digest, status,
            budget_cap_cents, revision, submitted_by_principal_id, created_at, updated_at)
            VALUES ('camp1', ?, ?, ?, ?, 'running', 10, 1, ?, ?, ?)""",
            (owner["org_id"], project["id"], json.dumps(spec), "c" * 64, owner["id"], NOW, NOW),
        )
        db.execute(
            """INSERT INTO campaign_stage_attempts (id, campaign_id, stage_key, attempt, status,
            hold_cents, release_id, grant_id, operation_id, revision, created_at, updated_at,
            provider_id) VALUES ('att1', 'camp1', 's1', 1, 'granted', 0, ?, ?, NULL, 1, ?, ?,
            'salad')""",
            (grant["snapshot_release_id"], grant["id"] if by == "grant" else None, NOW, NOW),
        )


def _label(state, owner, snapshot_id, *labels):
    from tessera_control.license_labels import add_snapshot_labels

    with sqlite3.connect(state / "tessera.sqlite3") as db:
        add_snapshot_labels(db, owner, snapshot_id, labels, NOW)


def _trust(worker_id, classes, labels=None):
    entry = {"data_classes": list(classes), "worker_principal_ids": [worker_id]}
    if labels is not None:
        entry["allowed_license_labels"] = list(labels)
    document = {"schema": "tessera.provider-trust.v1", "providers": {"salad": entry}}
    install_policy(policy_from_document(document, "file"))


def _pulls(client, token):
    return [_manifest(client, token).status_code, _first_chunk(client, token).status_code]


# ---------------------------------------------------------------- send_classes


@pytest.mark.parametrize("by", ["grant", "release"])
def test_stage_narrowed_below_the_input_class_is_refused_at_ticket_issue(salad, by):
    state, owner, project, worker, snapshot, grant, lease, client, op = salad
    _trust(worker["id"], DERIVED)
    _make_private(state, snapshot["id"])
    _link_campaign(state, owner, project, snapshot, grant, send_classes=["public"], by=by)
    refused = _issue(client, op, lease)
    assert refused.status_code == 403 and "private_derived" in refused.json()["detail"]


def test_a_class_change_after_issue_is_refused_at_the_next_pull(salad):
    state, owner, project, worker, snapshot, grant, lease, client, op = salad
    _trust(worker["id"], DERIVED)
    _link_campaign(state, owner, project, snapshot, grant, send_classes=["public"])
    token = _issue(client, op, lease).json()["token"]
    assert _pulls(client, token) == [200, 200]
    # The deployment trust setting still admits private_derived; the stage does not.
    _make_private(state, snapshot["id"])
    for response in (_manifest(client, token), _first_chunk(client, token)):
        assert response.status_code == 401 and response.json() == INVALID


def test_narrowing_recorded_after_issue_stops_the_next_pull(salad):
    state, owner, project, worker, snapshot, grant, lease, client, op = salad
    _trust(worker["id"], DERIVED)
    _make_private(state, snapshot["id"])
    token = _issue(client, op, lease).json()["token"]  # not yet linked to a campaign
    assert _pulls(client, token) == [200, 200]
    _link_campaign(state, owner, project, snapshot, grant, send_classes=["public"])
    assert _manifest(client, token).status_code == 401
    assert _first_chunk(client, token).status_code == 401


def test_a_wider_narrowing_never_widens_the_deployment_trust(salad):
    state, owner, project, worker, snapshot, grant, lease, client, op = salad
    # No trust file: Salad receives public only, whatever the stage names.
    _make_private(state, snapshot["id"])
    _link_campaign(
        state, owner, project, snapshot, grant, send_classes=["public", "private_derived"]
    )
    assert _issue(client, op, lease).status_code == 403
    narrowed, _ = data_class.campaign_input_narrowing(
        sqlite3.connect(state / "tessera.sqlite3"), op
    )
    assert narrowed == frozenset({"public", "private_derived"})


@pytest.mark.parametrize("linked", [False, True])
def test_unnarrowed_stage_and_unlinked_operation_keep_deployment_trust_alone(salad, linked):
    """An operation no campaign attempt links to (a human grant, or anything recorded
    before stage narrowing was re-checked) and a stage without send_classes behave exactly
    as before: the deployment trust setting alone decides."""
    state, owner, project, worker, snapshot, grant, lease, client, op = salad
    if linked:
        _link_campaign(state, owner, project, snapshot, grant, send_classes=None)
    with sqlite3.connect(state / "tessera.sqlite3") as db:
        assert data_class.campaign_input_narrowing(db, op) == (None, None)
    _make_private(state, snapshot["id"])
    assert _issue(client, op, lease).status_code == 403  # public only without a file
    _trust(worker["id"], DERIVED)
    token = _issue(client, op, lease).json()["token"]
    assert _pulls(client, token) == [200, 200]


# ---------------------------------------------------------------- licence labels


@pytest.mark.parametrize("send_classes", [None, ["public"], ["public", "private_derived"]])
@pytest.mark.parametrize("label", ["non-commercial", "no-redistribution"])
def test_a_restricted_label_never_reaches_salad_whatever_the_narrowing(salad, send_classes, label):
    state, owner, project, worker, snapshot, grant, lease, client, op = salad
    _trust(worker["id"], DERIVED, labels=["cc-by", "public-domain"])
    _label(state, owner, snapshot["id"], label)
    _link_campaign(state, owner, project, snapshot, grant, send_classes=send_classes)
    refused = _issue(client, op, lease)
    assert refused.status_code == 403 and label in refused.json()["detail"]


def test_a_label_added_after_issue_stops_the_next_pull(salad):
    state, owner, project, worker, snapshot, grant, lease, client, op = salad
    _trust(worker["id"], DERIVED, labels=["cc-by"])
    _label(state, owner, snapshot["id"], "cc-by")
    _link_campaign(state, owner, project, snapshot, grant, send_classes=["public"])
    token = _issue(client, op, lease).json()["token"]
    assert _pulls(client, token) == [200, 200]
    _label(state, owner, snapshot["id"], "non-commercial")  # labels are add-only
    for response in (_manifest(client, token), _first_chunk(client, token)):
        assert response.status_code == 401 and response.json() == INVALID


def test_an_unlisted_provider_receives_no_labelled_campaign_input(salad):
    """Without a trust file Salad is unlisted, so it may receive only unlabelled data."""
    state, owner, project, worker, snapshot, grant, lease, client, op = salad
    _label(state, owner, snapshot["id"], "non-commercial")
    _link_campaign(state, owner, project, snapshot, grant, send_classes=None)
    refused = _issue(client, op, lease)
    assert refused.status_code == 403 and "non-commercial" in refused.json()["detail"]


# ------------------------------------------------- legacy rows and tenant filter


def _legacy_attempt(state):
    with sqlite3.connect(state / "tessera.sqlite3") as db:
        db.execute("UPDATE campaign_stage_attempts SET provider_id = NULL")


def _legacy_rows(state):
    with sqlite3.connect(state / "tessera.sqlite3") as db:
        db.row_factory = None
        return db.execute(
            "SELECT a.campaign_id, a.stage_key, a.provider_id, c.spec_json, c.org_id, "
            "c.project_id FROM campaign_stage_attempts a JOIN campaigns c "
            "ON c.id = a.campaign_id"
        ).fetchall()


def test_a_legacy_row_without_a_provider_resolves_through_the_spec_stage(salad):
    state, owner, project, worker, snapshot, grant, lease, client, op = salad
    _trust(worker["id"], DERIVED, labels=["cc-by"])
    _label(state, owner, snapshot["id"], "non-commercial")
    _link_campaign(state, owner, project, snapshot, grant, send_classes=None)
    _legacy_attempt(state)
    rows = _legacy_rows(state)
    assert rows[0][2] is None
    with (
        sqlite3.connect(state / "tessera.sqlite3") as db,
        pytest.raises(data_class.DataClassRefused, match="non-commercial"),
    ):
        # Neither the attempt nor the route names a provider: the spec stage's does.
        data_class._require_campaign_licence_labels(db, rows, snapshot["id"], None)


def test_an_unresolvable_provider_is_refused(salad):
    state, owner, project, worker, snapshot, grant, lease, client, op = salad
    _link_campaign(state, owner, project, snapshot, grant, send_classes=None)
    _legacy_attempt(state)
    row = list(_legacy_rows(state)[0])
    row[3] = "{not json"  # the stored spec cannot be read
    with (
        sqlite3.connect(state / "tessera.sqlite3") as db,
        pytest.raises(data_class.DataClassRefused, match="cannot be determined"),
    ):
        data_class._require_campaign_licence_labels(db, [tuple(row)], snapshot["id"], None)


def test_another_orgs_attempts_are_not_returned(salad):
    state, owner, project, worker, snapshot, grant, lease, client, op = salad
    _link_campaign(state, owner, project, snapshot, grant, send_classes=["public"])
    with sqlite3.connect(state / "tessera.sqlite3") as db:
        assert data_class._campaign_attempts_for_operation(db, op)
        db.execute("UPDATE campaigns SET org_id = 'other-org'")
        assert data_class._campaign_attempts_for_operation(db, op) == []


def test_two_stages_sharing_one_release_intersect_their_narrowed_classes(salad):
    state, owner, project, worker, snapshot, grant, lease, client, op = salad
    source = {
        "kind": "snapshot",
        "name": "data",
        "snapshot_id": snapshot["id"],
        "digest": snapshot["digest"],
        "data_class": "public",
    }
    _link_campaign(
        state,
        owner,
        project,
        snapshot,
        grant,
        send_classes=["public", "private_derived"],
        by="release",
    )
    spec = _spec2(
        _stage2("s1", source, send_classes=["public", "private_derived"]),
        _stage2("s2", source, send_classes=["public"]),
    )
    with sqlite3.connect(state / "tessera.sqlite3") as db:
        db.execute("UPDATE campaigns SET spec_json = ?", (json.dumps(spec),))
        db.execute(
            """INSERT INTO campaign_stage_attempts (id, campaign_id, stage_key, attempt, status,
            hold_cents, release_id, grant_id, operation_id, revision, created_at, updated_at,
            provider_id) SELECT 'att2', campaign_id, 's2', 1, status, 0, release_id, NULL, NULL,
            1, created_at, updated_at, 'salad' FROM campaign_stage_attempts WHERE id = 'att1'"""
        )
        attempts = data_class._campaign_attempts_for_operation(db, op)
        assert {row[1] for row in attempts} == {"s1", "s2"}
        narrowed, _digest = data_class._campaign_narrowing(db, attempts)
    assert narrowed == frozenset({"public"})
