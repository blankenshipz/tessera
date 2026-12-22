"""A chunk-stored cut manifest keeps its licence labels, and an unreadable one is licensed."""

from __future__ import annotations

import json

import pytest
import salad_campaign_fixture  # noqa: F401 - registers the third-party provider
from campaign_fixture import Env
from test_cut_manifest_reader import store_cut

from tessera_control import provider_trust
from tessera_control.license_labels import UNKNOWN_LINEAGE
from tessera_control.licensed_inputs import (
    LicensedSnapshotRefused,
    cut_source_labels,
    provider_may_receive_licensed,
    require_snapshot_allowed,
    snapshot_licensed_labels,
)
from tessera_control.store import _connect

V1, V2 = "tessera-dated-rows-v1", "tessera-dated-rows-v2"
LICENCE = "vendor-x"


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


@pytest.fixture
def db(env):
    connection = _connect(env.state / "tessera.sqlite3")
    yield connection
    connection.close()


def _cut(env, document, *, chunked=True):
    raw = document if isinstance(document, bytes) else json.dumps(document).encode()
    return store_cut(env, {"dated-rows.json": raw}, chunked=chunked)


def _sources(*labels):
    return [{"connector_id": f"a.b{i}", "licence_label": x} for i, x in enumerate(labels)]


def _refused(db, snapshot):
    assert not provider_may_receive_licensed("salad")
    with pytest.raises(LicensedSnapshotRefused) as refused:
        require_snapshot_allowed(db, "salad", snapshot)
    with pytest.raises(LicensedSnapshotRefused):
        provider_trust.provider_admits(db, "salad", "worker", snapshot)
    require_snapshot_allowed(db, "local-docker", snapshot)  # the operator's own capacity
    return refused.value.labels


@pytest.mark.parametrize("version", [V1, V2])
def test_a_chunked_licensed_manifest_is_licensed_and_refused_to_a_third_party(env, db, version):
    snapshot = _cut(env, {"version": version, "sources": _sources("synthetic", LICENCE)})
    assert cut_source_labels(db, snapshot) == {"synthetic", LICENCE}
    assert snapshot_licensed_labels(db, snapshot) == [LICENCE]
    assert _refused(db, snapshot) == [LICENCE]


def test_a_chunked_public_manifest_is_not_licensed(env, db):
    snapshot = _cut(env, {"version": V2, "sources": _sources("synthetic")})
    assert snapshot_licensed_labels(db, snapshot) == []
    require_snapshot_allowed(db, "salad", snapshot)


def test_a_listed_but_unreadable_manifest_is_unknown_lineage(env, db):
    snapshot = _cut(env, {"version": V2, "sources": _sources("synthetic")})
    db.execute("DELETE FROM snapshot_chunks WHERE owner_id=?", (snapshot,))
    assert cut_source_labels(db, snapshot) == {UNKNOWN_LINEAGE}
    assert _refused(db, snapshot) == [UNKNOWN_LINEAGE]


@pytest.mark.parametrize("chunked", [False, True])
@pytest.mark.parametrize(
    "sources",
    [
        {},
        {"sources": None},
        {"sources": []},
        {"sources": "a.b"},
        {"sources": ["a.b"]},
        {"sources": [{"connector_id": "a.b"}]},
        {"sources": _sources("synthetic", "")},
        {"sources": _sources("synthetic", None)},
    ],
    ids=["missing", "null", "empty", "text", "not-objects", "no-label", "blank", "null-label"],
)
def test_a_v2_manifest_without_valid_sources_is_unknown_lineage(env, db, sources, chunked):
    snapshot = _cut(env, {"version": V2, **sources}, chunked=chunked)
    assert cut_source_labels(db, snapshot) == {UNKNOWN_LINEAGE}
    assert _refused(db, snapshot) == [UNKNOWN_LINEAGE]


@pytest.mark.parametrize(
    ("document", "expected"),
    [
        ({"sources": _sources(LICENCE)}, {LICENCE}),
        ({"version": V1, "sources": _sources("synthetic")}, {"synthetic"}),
        ({"version": V1}, set()),
        ({"version": V1, "sources": []}, set()),
        ({"version": V1, "sources": "a.b"}, {UNKNOWN_LINEAGE}),
        ({"version": V1, "sources": [{}]}, {UNKNOWN_LINEAGE}),
        (b"not json", {UNKNOWN_LINEAGE}),
        ([], set()),
    ],
)
def test_v1_labels_are_unchanged(env, db, document, expected):
    assert cut_source_labels(db, _cut(env, document, chunked=False)) == expected


def test_a_snapshot_without_a_manifest_has_no_declared_labels(env, db):
    assert cut_source_labels(db, env.snapshot_id) == frozenset()
