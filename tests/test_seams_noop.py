"""The five seams of schema 103's release are wired and, as shipped, change nothing.

Existing admission suites (``test_availability_inputs``, ``test_fold_input_tail``,
``test_dated_rows_admission``) run unmodified through the same seams."""

from __future__ import annotations

import hashlib
import json

import pytest
from campaign_fixture import Env
from test_availability_inputs import PINNED, STRICT, _bind_plan
from test_cut_manifest_reader import store_cut
from test_dated_rows_admission import _files, _log

from tessera_control import (
    data_contract_checks,
    dated_rows_segments,
    holdout_admission,
    input_attestation_report,
    sealed_window_release_api,
)
from tessera_control.availability import (
    AS_OF_AFTER_SEALED_WINDOW_START,
    DATED_ROWS_INVALID,
    INPUT_AFTER_PLAN_TEST_START,
    INPUT_NOT_YET_AVAILABLE,
    AvailabilityRefused,
    check_spec_availability,
    snapshot_available_at,
)
from tessera_control.campaign_models import parse_spec
from tessera_control.dated_rows import CUT_MANIFEST, CUT_ROWS, write_cut
from tessera_control.store import _connect

V2 = json.dumps({"version": "tessera-dated-rows-v2", "kind": "as_of_cut", "segments": []}).encode()


@pytest.fixture
def env(tmp_path):
    (tmp_path / "env").mkdir(mode=0o700)
    return Env(tmp_path / "env")


@pytest.fixture
def db(env):
    connection = _connect(env.state / "tessera.sqlite3")
    yield connection
    connection.close()


def _cut_files(tmp_path):
    write_cut(_log(tmp_path), tmp_path / "cut", as_of="2026-01-06T00:00:00Z")
    return _files(tmp_path / "cut")


def _refusal(call):
    with pytest.raises(AvailabilityRefused) as refused:
        call()
    return refused.value.code


def test_the_stubs_answer_not_applicable():
    assert holdout_admission.exemption_applies(None, None) is False
    assert dated_rows_segments.available_at(None, "s", V2) is None
    assert dated_rows_segments.bare_cut_paths(None, "s", V2) is None
    assert data_contract_checks.check_spec(None, None) is None
    assert {r.path for r in sealed_window_release_api.router.routes} == {
        "/data/sealed-windows/release"
    }
    assert {r.path for r in input_attestation_report.router.routes} == {
        "/worker/operations/{operation_id}/input-attestation",
        "/worker/operations/{operation_id}/inputs-scrubbed",
    }


def test_a_v1_inline_cut_reads_as_before_and_a_chunked_or_v2_one_is_refused(env, db, tmp_path):
    files = _cut_files(tmp_path)
    inline = store_cut(env, files, chunked=False)
    assert snapshot_available_at(db, inline) == "2026-01-06T00:00:00Z"
    for snapshot in (
        store_cut(env, files, chunked=True),
        store_cut(env, {CUT_MANIFEST: V2}, chunked=True),
        store_cut(env, {CUT_MANIFEST: V2, CUT_ROWS: files[CUT_ROWS]}, chunked=False),
        store_cut(env, {CUT_MANIFEST: files[CUT_MANIFEST]}, chunked=False),
    ):
        assert _refusal(lambda s=snapshot: snapshot_available_at(db, s)) == DATED_ROWS_INVALID


def test_an_inline_manifest_that_differs_from_its_inventory_is_refused(env, db, tmp_path):
    files = _cut_files(tmp_path)
    wrong = {CUT_MANIFEST: (len(files[CUT_MANIFEST]), "0" * 64)}
    snapshot = store_cut(env, files, chunked=False, entries=wrong)
    assert _refusal(lambda: snapshot_available_at(db, snapshot)) == DATED_ROWS_INVALID


def test_the_segment_seam_decides_a_chunked_cut(env, db, monkeypatch):
    snapshot = store_cut(env, {CUT_MANIFEST: V2, "segments/a.b/1.jsonl": b"x"}, chunked=True)
    seen = []

    def available_at(connection, snapshot_id, manifest):
        seen.append((snapshot_id, manifest))
        return "2026-01-06T00:00:00Z"

    monkeypatch.setattr(dated_rows_segments, "available_at", available_at)
    assert snapshot_available_at(db, snapshot) == "2026-01-06T00:00:00Z"
    assert seen == [(snapshot, V2)]


def _spec(env, snapshot, as_of):
    source = {
        "kind": "snapshot",
        "name": "cut",
        "snapshot_id": snapshot,
        "digest": env.snapshot_digest,
        "data_class": "public",
    }
    spec = env.spec()
    stage = spec["stages"][0]
    stage["inputs"] = [source]
    spec["stages"] = [stage]
    return parse_spec(spec).model_copy(update={**PINNED, "as_of": as_of})


def test_the_holdout_seam_lifts_the_sealed_ceiling_and_the_test_start_cap_only(
    env, db, monkeypatch, tmp_path
):
    # The cut is available on 2026-01-06, after the plan's first test day.
    policy = {"test_years": [2026], "holdout_window": ("2027-01-01", "2027-12-31")}
    _bind_plan(monkeypatch, lambda connection, module_id: policy)
    snapshot = store_cut(env, _cut_files(tmp_path), chunked=False)
    past, inside = (
        _spec(env, snapshot, f"{day}T00:00:00Z") for day in ("2028-01-05", "2026-06-01")
    )
    early = _spec(env, snapshot, "2026-01-05T00:00:00Z")

    def check(spec):
        return check_spec_availability(db, spec, STRICT)

    assert _refusal(lambda: check(past)) == AS_OF_AFTER_SEALED_WINDOW_START
    assert _refusal(lambda: check(inside)) == INPUT_AFTER_PLAN_TEST_START
    monkeypatch.setattr(holdout_admission, "exemption_applies", lambda connection, spec: True)
    check(past)
    check(inside)
    assert _refusal(lambda: check(early)) == INPUT_NOT_YET_AVAILABLE


def test_the_data_contract_seam_runs_last_and_can_refuse(env, db, monkeypatch, tmp_path):
    snapshot = store_cut(env, _cut_files(tmp_path), chunked=False)
    spec = _spec(env, snapshot, "2026-02-01T00:00:00Z")
    check_spec_availability(db, spec)
    calls = []

    def refuse(connection, checked):
        calls.append(checked)
        raise AvailabilityRefused("cut_mode_not_planned", "synthetic")

    monkeypatch.setattr(data_contract_checks, "check_spec", refuse)
    assert _refusal(lambda: check_spec_availability(db, spec)) == "cut_mode_not_planned"
    assert calls == [spec]
    early = _spec(env, snapshot, "2026-01-05T00:00:00Z")
    assert _refusal(lambda: check_spec_availability(db, early)) == INPUT_NOT_YET_AVAILABLE
    assert len(calls) == 1


def test_the_tail_seam_sets_the_bare_cut_file_set(env, monkeypatch, tmp_path):
    import test_fold_input_tail as tail
    from test_availability_inputs import World, _grants_to

    (tmp_path / "world").mkdir(mode=0o700)
    world = World(tmp_path / "world")
    _grants_to(world)
    tail._declare(monkeypatch)
    files = tail._bounded(tmp_path)
    extra = {**files, "segments/a.b/1.jsonl": b"x"}
    spec = tail._spec_for(world.env)
    check_spec_availability(tail._tail_db(world.env, files), spec)
    code = _refusal(lambda: check_spec_availability(tail._tail_db(world.env, extra), spec))
    assert code == "test_input_snapshot_not_bare_cut"
    monkeypatch.setattr(
        dated_rows_segments, "bare_cut_paths", lambda connection, snapshot, raw: frozenset(extra)
    )
    # The manifest is offered to the seam only when it was read and verified.
    pinned = tail._tail_db(world.env, extra)
    entries = [
        {"relative_path": k, "size": len(v), "sha256": hashlib.sha256(v).hexdigest()}
        for k, v in extra.items()
    ]
    pinned.execute(
        "UPDATE source_snapshots SET manifest_json=?", (json.dumps({"entries": entries}),)
    )
    check_spec_availability(pinned, spec)


def test_the_two_routers_are_mounted_and_add_no_route(env, monkeypatch):
    from fastapi import APIRouter
    from fastapi.testclient import TestClient

    from tessera_control.api import create_app
    from tessera_control.route_access import access_table, unclassified

    before = access_table(create_app(env.state))
    for module, path in (
        (sealed_window_release_api, "/synthetic-release"),
        (input_attestation_report, "/synthetic-attestation"),
    ):
        router = APIRouter()
        router.add_api_route(path, lambda: {"mounted": True}, methods=["GET"])
        monkeypatch.setattr(module, "router", router)
    app = create_app(env.state)
    added = {("GET", "/synthetic-release"), ("GET", "/synthetic-attestation")}
    assert set(access_table(app)) - set(before) == added
    assert set(unclassified(app)) == added  # a real route must declare its access
    client = TestClient(app)
    assert all(client.get(path).json() == {"mounted": True} for _, path in added)
