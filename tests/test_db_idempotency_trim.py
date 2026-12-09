"""Offline trim of pre-ADR-0273 route idempotency rows (``tessera db trim-idempotency``).

Synthetic control state only: a fake-transport proxy route in a temporary state directory,
its idempotency rows put back into the full-state form older code wrote. No provider effects.
"""

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from test_salad_proxy import dispatch, fixture, request

from tessera_control import db_idempotency_trim as trim
from tessera_control import recovery
from tessera_control.cli import main as cli_main
from tessera_control.remote_execution import digest_only
from tessera_control.store import (
    IDEMPOTENCY_STUB_KEY,
    Conflict,
    StoreError,
    _database_path,
    canonical_digest,
)

CAMPAIGN_PATH = "/campaigns/campaign_fixture/approve"
OTHER_INTERNAL_PATH = "/internal/remote/fixture/unknown-kind"


def _db(h):
    connection = sqlite3.connect(_database_path(h.journey.state))
    connection.row_factory = sqlite3.Row
    return connection


def _states(db, route_id):
    return [
        json.loads(row[0])
        for row in db.execute(
            "SELECT payload_json FROM events WHERE event_type='remote_execution.state' "
            "AND json_extract(payload_json,'$.id')=? ORDER BY cursor",
            (route_id,),
        )
    ]


def _encode(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def _poll(h):
    req, preflight = request(h, "read_group", action="observe")
    result = h.proxy.request_fake(req, preflight=preflight)
    h.store.record(h.worker, h.route["id"], req.effect_id, result.observation)
    return req.effect_id, result.observation


def _legacy_rows(h):
    """Put each internal route stub back to the full state the older code stored there."""
    with _db(h) as db:
        states = _states(db, h.route["id"])
        by_digest = {canonical_digest(s): s for s in states}
        rows = db.execute(
            "SELECT rowid, path, response_json FROM idempotency WHERE path LIKE '/internal/%'"
        ).fetchall()
        for row in rows:
            stub = json.loads(row["response_json"])
            # A claim for create/start returned the state with its unsaved budget binding;
            # any full state stands in for such a one-use row.
            full = by_digest.get(stub["digest"], states[-1])
            assert row["path"].endswith("/receipts") is False or stub["digest"] in by_digest
            db.execute(
                "UPDATE idempotency SET response_json=? WHERE rowid=?", (_encode(full), row[0])
            )
        principal = db.execute("SELECT principal_id, org_id FROM idempotency LIMIT 1").fetchone()
        for key, path in (("campaign-key", CAMPAIGN_PATH), ("other-key", OTHER_INTERNAL_PATH)):
            db.execute(
                "INSERT INTO idempotency (principal_id, org_id, idempotency_key, method, path, "
                "request_digest, response_status, response_json, created_at) "
                "VALUES (?, ?, ?, 'POST', ?, ?, 200, ?, ?)",
                (
                    principal[0],
                    principal[1],
                    key,
                    path,
                    "f" * 64,
                    _encode({"large": "x" * 5000}),
                    datetime.now(UTC).isoformat(),
                ),
            )
    return len(rows)


def _finish(h, *, reconcile=True, expire=True, confirm=True):
    """Settle the route in control's own records, as the end of a real route would."""
    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    with _db(h) as db:
        state = _states(db, h.route["id"])[-1]
        grant = db.execute(
            "SELECT grant_id FROM external_operations WHERE operation_id=?",
            (state["proposal"]["operation_id"],),
        ).fetchone()[0]
        if reconcile:
            db.execute("UPDATE execution_grants SET status='reconciled' WHERE id=?", (grant,))
        if expire:
            db.execute(
                "UPDATE execution_leases SET expires_at=?, hard_expires_at=? WHERE grant_id=?",
                (past, past, grant),
            )
        if confirm:
            state["revision"] += 1
            state.update(termination_confirmed=True, provider_status="stopped")
            state["receipts"][-1]["provenance"] = "provider"
            last = db.execute(
                "SELECT * FROM events WHERE event_type='remote_execution.state' "
                "ORDER BY cursor DESC LIMIT 1"
            ).fetchone()
            db.execute(
                "INSERT INTO events (org_id, project_id, task_id, event_type, resource_revision, "
                "actor_principal_id, created_at, payload_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    last["org_id"],
                    last["project_id"],
                    last["task_id"],
                    "remote_execution.state",
                    state["revision"],
                    last["actor_principal_id"],
                    datetime.now(UTC).isoformat(),
                    _encode(state),
                ),
            )


@pytest.fixture
def route(tmp_path):
    h = fixture(tmp_path)
    dispatch(h, "create")
    _poll(h)
    h.last_effect, h.last_observation = _poll(h)
    h.legacy = _legacy_rows(h)
    h.state_dir = h.journey.state
    return h


def _backup(h, tmp_path):
    out = tmp_path / "backups"
    out.mkdir(exist_ok=True)
    bundle = out / f"bundle-{len(list(out.iterdir()))}"
    recovery.backup_state(h.state_dir, bundle, max_bytes=1 << 30)
    return bundle


def _rows(h):
    with _db(h) as db:
        return {
            (r["path"], r["idempotency_key"]): r["response_json"]
            for r in db.execute("SELECT path, idempotency_key, response_json FROM idempotency")
        }


def test_dry_run_counts_and_changes_nothing(route):
    before = _rows(route)
    unfinished = trim.trim_idempotency(route.state_dir)
    assert unfinished["status"] == "dry_run"
    assert unfinished["rows_trimmed"] == 0
    assert unfinished["rows_skipped"]["skipped_route_not_finished"] == route.legacy
    assert unfinished["rows_skipped"]["skipped_other_path"] == 1
    _finish(route)
    plan = trim.trim_idempotency(route.state_dir)
    assert plan["rows_trimmed"] == route.legacy
    assert plan["response_bytes_freed"] > 0
    assert plan["response_bytes_after"] < plan["response_bytes_before"] / 10
    assert _rows(route) == before
    assert not (route.state_dir / trim.RECEIPT_DIR).exists()


@pytest.mark.parametrize("missing", ["reconcile", "expire", "confirm"])
def test_any_open_authority_keeps_the_route(route, missing):
    _finish(route, **{missing: False})
    plan = trim.trim_idempotency(route.state_dir)
    assert plan["rows_trimmed"] == 0
    assert plan["rows_skipped"]["skipped_route_not_finished"] == route.legacy


def test_apply_refuses_without_a_fresh_matching_backup(route, tmp_path):
    _finish(route)
    before = _rows(route)
    with pytest.raises(StoreError, match="needs --backup"):
        trim.trim_idempotency(route.state_dir, apply=True)
    with pytest.raises(StoreError):
        trim.trim_idempotency(route.state_dir, apply=True, backup=tmp_path / "absent")
    bundle = _backup(route, tmp_path)
    with pytest.raises(StoreError, match="not fresh"):
        trim.trim_idempotency(
            route.state_dir,
            apply=True,
            backup=bundle,
            now=datetime.now(UTC) + timedelta(days=2),
        )
    # A backup taken before the latest event is not this database.
    with _db(route) as db:
        last = db.execute("SELECT * FROM events ORDER BY cursor DESC LIMIT 1").fetchone()
        db.execute(
            "INSERT INTO events (org_id, project_id, task_id, event_type, resource_revision, "
            "actor_principal_id, created_at, payload_json) VALUES (?, ?, ?, 'fixture.later', 1, "
            "?, ?, '{}')",
            (
                last["org_id"],
                last["project_id"],
                last["task_id"],
                last["actor_principal_id"],
                datetime.now(UTC).isoformat(),
            ),
        )
    with pytest.raises(StoreError, match="event watermark"):
        trim.trim_idempotency(route.state_dir, apply=True, backup=bundle)
    assert _rows(route) == before
    assert not (route.state_dir / trim.RECEIPT_DIR).exists()


def test_apply_trims_only_finished_route_rows_and_writes_a_receipt(route, tmp_path):
    _finish(route)
    before = _rows(route)
    bundle = _backup(route, tmp_path)
    receipt = trim.trim_idempotency(route.state_dir, apply=True, backup=bundle, batch_bytes=1)
    assert receipt["status"] == "trimmed"
    assert receipt["rows_trimmed"] == receipt["rows_committed"] == route.legacy
    assert receipt["batches_committed"] >= route.legacy
    assert receipt["backup"]["event_watermark"] > 0
    after = _rows(route)
    for (path, key), stored in after.items():
        if not path.startswith(("/internal/remote/route_", "/internal/salad/route_")):
            # Campaign, human and every other path: byte for byte unchanged.
            assert stored == before[(path, key)], path
            continue
        stub = json.loads(stored)
        assert stub[IDEMPOTENCY_STUB_KEY] == "digest_only"
        assert stub["digest"] == canonical_digest(json.loads(before[(path, key)]))
        assert ("route_id" in stub) == path.endswith("/receipts")
    files = list((route.state_dir / trim.RECEIPT_DIR).glob("*.json"))
    assert len(files) == 1
    written = json.loads(files[0].read_text())
    assert written["change_set_sha256"] == receipt["change_set_sha256"]
    assert written["response_bytes_freed"] == receipt["response_bytes_freed"] > 0
    # The backup is kept and still restorable; a second run has nothing left to do.
    assert recovery.verify_restorable(bundle)["backup_id"] == receipt["backup"]["backup_id"]
    again = trim.trim_idempotency(route.state_dir)
    assert again["rows_trimmed"] == 0
    assert again["rows_skipped"]["skipped_already_stub"] == route.legacy


def test_replay_after_trim_follows_the_digest_stub_rules(route, tmp_path):
    _finish(route)
    with _db(route) as db:
        legacy_receipt = json.loads(
            db.execute(
                "SELECT response_json FROM idempotency WHERE idempotency_key=?",
                (route.last_effect,),
            ).fetchone()[0]
        )
        one_use = db.execute(
            "SELECT idempotency_key, path, request_digest FROM idempotency "
            "WHERE path LIKE '%/observe' LIMIT 1"
        ).fetchone()
    trim.trim_idempotency(route.state_dir, apply=True, backup=_backup(route, tmp_path))
    # A retried receipt still gets exactly the state it returned the first time.
    replayed = route.store.record(
        route.worker, route.route["id"], route.last_effect, route.last_observation
    )
    assert replayed == legacy_receipt
    # A one-use key's row is never replayed.
    with pytest.raises(Conflict, match="no replayable response"):
        route.store._mutate(
            route.worker,
            one_use["idempotency_key"],
            "POST",
            one_use["path"],
            one_use["request_digest"],
            lambda _db, _live: pytest.fail("command must not run"),
            audience="worker",
            stub_response=digest_only,
        )


def test_receipt_whose_saved_state_differs_is_kept(route):
    _finish(route)
    with _db(route) as db:
        row = db.execute(
            "SELECT rowid, response_json FROM idempotency WHERE idempotency_key=?",
            (route.last_effect,),
        ).fetchone()
        changed = dict(json.loads(row[1]), cost_cents=7)
        db.execute(
            "UPDATE idempotency SET response_json=? WHERE rowid=?", (_encode(changed), row[0])
        )
    plan = trim.trim_idempotency(route.state_dir)
    assert plan["rows_skipped"]["skipped_receipt_unmatched"] == 1
    assert plan["rows_trimmed"] == route.legacy - 1


def test_apply_refuses_while_the_database_is_open(route, tmp_path):
    _finish(route)
    bundle = _backup(route, tmp_path)
    holder = _db(route)
    try:
        holder.execute("BEGIN IMMEDIATE")
        with pytest.raises(StoreError):
            trim.trim_idempotency(route.state_dir, apply=True, backup=bundle)
    finally:
        holder.rollback()
        holder.close()


def test_cli_dry_run_is_the_default(route, capsys):
    _finish(route)
    assert cli_main(["db", "trim-idempotency", "--state-dir", str(route.state_dir)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["status"] == "dry_run" and printed["rows_trimmed"] == route.legacy
    assert cli_main(["db", "trim-idempotency", "--state-dir", str(route.state_dir), "--apply"]) == 1
    assert "needs --backup" in capsys.readouterr().err
