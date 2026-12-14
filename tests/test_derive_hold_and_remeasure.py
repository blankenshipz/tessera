"""A failed derive of a retained metrics file is held, not a permanent miss (ADR 0253).

Real stores, runner and a fake worker on temporary state. A lock or revision conflict on
``derive_measurement`` is retried with the same backoff as other post-verification
bookkeeping; a persistent refusal holds the stage instead of concluding
``metrics_incomplete``. A genuinely missing field is still a permanent miss. The owner's
re-measure command then re-derives a settled miss from the hash-checked artifact.
"""

from __future__ import annotations

import json

import pytest
from campaign_runner_harness import World, dump, stage_spec

from tessera_control import campaign_bookkeeping_hold as bookkeeping
from tessera_control.campaign_bookkeeping_hold import DERIVE_VALUE_MISSING, is_holdable_refusal
from tessera_control.campaign_metric_verification import METRICS_INCOMPLETE
from tessera_control.campaign_receipt_read import load_verified_receipt
from tessera_control.campaign_remeasure import REMEASURE_EVENT
from tessera_control.experiments import ExperimentStore
from tessera_control.store import Conflict, StoreError, canonical_digest, utc_now

ACTIVE_AFTER_EXIT = {"exited", "collected", "resolved", "measured", "reconciled"}
REQUIRED = [{"name": "score", "path": "data.json", "json_pointer": "/score", "required": True}]


class Clock:
    """The step executor's monotonic clock, moved past each held backoff by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _refuse_derive(monkeypatch, times: int | None, error=StoreError):
    """Make ``derive_output_measurement`` refuse ``times`` times (None: always)."""
    original = ExperimentStore.derive_output_measurement
    calls: list[str] = []

    def refusing(self, principal, *args, **kwargs):
        from tessera_control.campaign_delegation import CAMPAIGN_DELEGATION_KEY

        if CAMPAIGN_DELEGATION_KEY in principal:
            calls.append("derive_measurement")
            if times is None or len(calls) <= times:
                raise error("synthetic derive_measurement refusal")
        return original(self, principal, *args, **kwargs)

    monkeypatch.setattr(ExperimentStore, "derive_output_measurement", refusing)
    return calls


def _missing_derive(monkeypatch):
    """Force every delegated derive to look like a missing pointer value."""
    original = ExperimentStore.derive_output_measurement

    def refusing(self, principal, *args, **kwargs):
        from tessera_control.campaign_delegation import CAMPAIGN_DELEGATION_KEY

        if CAMPAIGN_DELEGATION_KEY in principal:
            raise Conflict(DERIVE_VALUE_MISSING)
        return original(self, principal, *args, **kwargs)

    monkeypatch.setattr(ExperimentStore, "derive_output_measurement", refusing)


def _world(tmp_path, *, stages: int = 1) -> tuple[World, str, Clock]:
    world = World(tmp_path)
    clock = Clock()
    world.runner.steps.monotonic = clock
    spec = world.env.spec()
    first = stage_spec(
        world.env, "s1", metrics=REQUIRED, output_paths=["data.json"], max_exposure_cents=4
    )
    stages_spec = [first]
    if stages > 1:
        stages_spec.append(
            stage_spec(
                world.env,
                "s2",
                metrics=REQUIRED,
                output_paths=["data.json"],
                max_exposure_cents=4,
                inputs=[
                    first["inputs"][0],
                    {"kind": "stage", "name": "up", "stage": "s1", "paths": ["data.json"]},
                ],
            )
        )
        spec["budget_cap_cents"] = 10
    spec["stages"] = stages_spec
    campaign = world.campaign(spec)
    return world, campaign["id"], clock


def _attempt(world: World, cid: str):
    rows = world.attempts(cid)
    return rows[0]


def _held(world: World, cid: str, step: str) -> list:
    return world.env.query(
        "SELECT * FROM campaign_step_intents WHERE campaign_id=? AND step=? "
        "AND status='pending' AND error_class LIKE 'held:%'",
        cid,
        step,
    )


def _tick_held(world: World, cid: str, clock: Clock, step: str, tries: int) -> None:
    for _ in range(400):
        world.runner.tick()
        world.poller.run(max_cycles=1)
        held = _held(world, cid, step)
        if held and bookkeeping.held_count(held[0]["error_class"]) >= tries:
            return
        clock.now += bookkeeping.MAX_HELD_BACKOFF_SECONDS + 1
        assert world.status(cid) not in {"failed", "stopped"}, dump(world, cid)
    raise AssertionError(f"{step} never held at {tries}\n" + dump(world, cid))


def _artifact_sha(world: World, cid: str, path: str = "data.json") -> str:
    attempt = _attempt(world, cid)
    manifest = world.row(
        "SELECT artifacts_json FROM artifact_manifests WHERE id=?", attempt["manifest_id"]
    )
    assert manifest is not None, dump(world, cid)
    items = json.loads(manifest["artifacts_json"])
    entry = next(item for item in items if item["relative_path"] == path)
    return entry["sha256"]


def _spend(world: World, cid: str) -> tuple:
    campaign = world.row("SELECT held_cents, settled_cents FROM campaigns WHERE id=?", cid)
    attempt = _attempt(world, cid)
    return (
        campaign["held_cents"],
        campaign["settled_cents"],
        attempt["hold_cents"],
        attempt["settled_cents"],
    )


def _remeasure(world: World, cid: str, sha: str, key: str = "remeasure-1", **over):
    body = {
        "stage_key": "s1",
        "attempt": 1,
        "reason": "metrics file was retained; derive missed it",
        "artifact_sha256": sha,
        **over,
    }
    return world.env.store.remeasure_campaign(
        world.env.human(), cid, key, canonical_digest(body), body
    )


# -- is_holdable_refusal ---------------------------------------------------------------


def test_a_lock_or_revision_conflict_on_derive_is_holdable():
    assert is_holdable_refusal("derive_measurement", StoreError("database is locked"))
    assert is_holdable_refusal(
        "derive_measurement", Conflict("Experiment attempt revision is no longer current.")
    )
    assert is_holdable_refusal("resolve_attempt", Conflict("stale"))
    assert not is_holdable_refusal("derive_measurement", Conflict(DERIVE_VALUE_MISSING))
    assert not is_holdable_refusal("derive_measurement", ValueError("no"))


# -- derive hold -----------------------------------------------------------------------


def test_a_lock_on_derive_is_retried_then_succeeds(tmp_path, monkeypatch):
    world, cid, clock = _world(tmp_path)
    calls = _refuse_derive(monkeypatch, times=1, error=StoreError)
    _tick_held(world, cid, clock, "derive_measurement", 1)
    clock.now += bookkeeping.MAX_HELD_BACKOFF_SECONDS + 1
    world.tick_all(cid)
    assert world.status(cid) == "succeeded", dump(world, cid)
    assert world.stages(cid) == {"s1": "succeeded"}
    attempt = _attempt(world, cid)
    assert attempt["status"] == "succeeded"
    assert attempt["failure_class"] is None
    measured = json.loads(attempt["measurements_json"] or "[]")
    assert any(item.get("name") == "score" and item.get("value") == 3 for item in measured)
    assert len(calls) >= 2


def test_a_persistent_derive_failure_is_held_not_metrics_incomplete(tmp_path, monkeypatch):
    world, cid, clock = _world(tmp_path)
    _refuse_derive(monkeypatch, times=None, error=StoreError)
    _tick_held(world, cid, clock, "derive_measurement", bookkeeping.HELD_REPLAY_LIMIT)
    for _ in range(5):
        clock.now += bookkeeping.MAX_HELD_BACKOFF_SECONDS + 1
        world.runner.tick()
    world.poller.run(max_cycles=1)
    attempt = _attempt(world, cid)
    assert attempt["status"] in ACTIVE_AFTER_EXIT, dump(world, cid)
    assert attempt["status"] != "failed_permanent"
    assert attempt["failure_class"] != METRICS_INCOMPLETE
    assert world.stages(cid)["s1"] == "running"
    assert world.status(cid) == "running"
    events = world.events_of(bookkeeping.NEEDS_OPERATOR_EVENT)
    assert events, dump(world, cid)


def test_a_genuinely_absent_field_is_still_metrics_incomplete(tmp_path):
    world, cid, _clock = _world(tmp_path)
    world.default_scenario = (0, {"data.json": json.dumps({"other": 1})})
    world.tick_all(cid)
    attempt = _attempt(world, cid)
    assert attempt["status"] == "failed_permanent", dump(world, cid)
    assert attempt["failure_class"] == METRICS_INCOMPLETE
    assert world.status(cid) == "failed"
    assert not _held(world, cid, "derive_measurement")


# -- re-measure ------------------------------------------------------------------------


def _settle_incomplete_with_file(tmp_path, monkeypatch, stages: int = 1):
    """Complete metrics file, but the first-run derive looks like a missing pointer."""
    world, cid, _clock = _world(tmp_path, stages=stages)
    _missing_derive(monkeypatch)
    world.tick_all(cid)
    attempt = _attempt(world, cid)
    assert attempt["status"] == "failed_permanent", dump(world, cid)
    assert attempt["failure_class"] == METRICS_INCOMPLETE
    sha = _artifact_sha(world, cid)
    spend = _spend(world, cid)
    monkeypatch.undo()
    return world, cid, sha, spend


def test_remeasure_corrects_a_settled_incomplete_attempt(tmp_path, monkeypatch):
    world, cid, sha, spend = _settle_incomplete_with_file(tmp_path, monkeypatch, stages=2)
    status, body = _remeasure(world, cid, sha)
    assert status == 200, body
    assert body["corrected"] is True
    assert body["campaign_status"] == "running"
    assert "s2" in body["later_stages_pending"]
    assert body["steering_paused"] is True
    assert world.stages(cid) == {"s1": "succeeded", "s2": "pending"}
    attempt = _attempt(world, cid)
    assert attempt["status"] == "succeeded"
    assert attempt["failure_class"] is None
    measured = json.loads(attempt["measurements_json"] or "[]")
    assert any(item.get("name") == "score" and item.get("value") == 3 for item in measured)
    assert _spend(world, cid) == spend
    steering = world.row(
        "SELECT paused, paused_reason FROM campaign_steering WHERE campaign_id=?", cid
    )
    assert steering is not None and steering["paused"] == 1
    # A further runner tick must not start the next paid stage while steering is paused.
    world.runner.tick()
    world.poller.run(max_cycles=1)
    assert world.stages(cid)["s2"] == "pending", dump(world, cid)
    assert world.status(cid) == "running"
    from tessera_control.store import _connect as connect

    db = connect(world.env.store.database_path)
    try:
        verified = load_verified_receipt(db, cid)
    finally:
        db.close()
    assert verified is not None
    assert "running" in json.dumps(verified.receipt)
    events = world.events_of(REMEASURE_EVENT)
    assert events, dump(world, cid)


def test_remeasure_succeeds_the_campaign_when_the_stage_was_last(tmp_path, monkeypatch):
    world, cid, sha, spend = _settle_incomplete_with_file(tmp_path, monkeypatch, stages=1)
    status, body = _remeasure(world, cid, sha)
    assert status == 200, body
    assert body["corrected"] is True
    assert body["campaign_status"] == "succeeded"
    assert body["later_stages_pending"] == []
    assert world.status(cid) == "succeeded"
    assert _spend(world, cid) == spend


def test_remeasure_is_idempotent_after_a_successful_correction(tmp_path, monkeypatch):
    world, cid, sha, spend = _settle_incomplete_with_file(tmp_path, monkeypatch)
    first = _remeasure(world, cid, sha, key="remeasure-1")
    assert first[0] == 200 and first[1]["corrected"] is True
    # Same idempotency key replays the recorded response.
    replayed = _remeasure(world, cid, sha, key="remeasure-1")
    assert replayed[0] == 200
    # A new key with the same hash is a no-write already-corrected response.
    second = _remeasure(world, cid, sha, key="remeasure-2")
    assert second[0] == 200
    assert second[1].get("already_corrected") is True
    assert _spend(world, cid) == spend
    revisions = world.env.query(
        "SELECT revision FROM campaign_receipt_revisions WHERE campaign_id=? ORDER BY revision",
        cid,
    )
    assert len(revisions) == 1


def test_remeasure_refuses_a_hash_mismatch(tmp_path, monkeypatch):
    world, cid, sha, spend = _settle_incomplete_with_file(tmp_path, monkeypatch)
    other = "ab" * 32
    assert other != sha
    with pytest.raises(Conflict, match="hash"):
        _remeasure(world, cid, other)
    assert _attempt(world, cid)["status"] == "failed_permanent"
    assert _attempt(world, cid)["failure_class"] == METRICS_INCOMPLETE
    assert _spend(world, cid) == spend
    assert world.events_of(REMEASURE_EVENT) == []


def test_remeasure_refuses_a_held_lease(tmp_path, monkeypatch):
    world, cid, sha, spend = _settle_incomplete_with_file(tmp_path, monkeypatch)
    attempt = _attempt(world, cid)
    grant_id = attempt["grant_id"]
    now = utc_now()
    # Re-open the settled grant and attach an unexpired lease.
    world.env.execute(
        "UPDATE execution_grants SET status='active' WHERE id=?",
        grant_id,
    )
    world.env.execute(
        """INSERT INTO execution_leases (
            id, grant_id, worker_principal_id, epoch,
            issued_at, expires_at, hard_expires_at, renewed_at
        ) VALUES (?, ?, ?, 1, ?, ?, ?, ?)""",
        "lease_remeasure_held",
        grant_id,
        world.env.worker["id"],
        now,
        "2099-01-01T00:00:00+00:00",
        "2099-01-01T00:00:00+00:00",
        now,
    )
    with pytest.raises(Conflict, match="lease"):
        _remeasure(world, cid, sha)
    assert _attempt(world, cid)["failure_class"] == METRICS_INCOMPLETE
    assert _spend(world, cid) == spend
    assert world.events_of(REMEASURE_EVENT) == []


# The sealed/held-out refusal runs on a real v2 sealed spec in
# tests/test_remeasure_campaign_state.py.


def test_remeasure_leaves_a_genuine_miss_incomplete(tmp_path):
    world, cid, _clock = _world(tmp_path)
    world.default_scenario = (0, {"data.json": json.dumps({"other": 1})})
    world.tick_all(cid)
    sha = _artifact_sha(world, cid)
    spend = _spend(world, cid)
    status, body = _remeasure(world, cid, sha)
    assert status == 200, body
    assert body["corrected"] is False
    assert body["still_incomplete"] is True
    assert _attempt(world, cid)["status"] == "failed_permanent"
    assert _attempt(world, cid)["failure_class"] == METRICS_INCOMPLETE
    assert world.status(cid) == "failed"
    assert _spend(world, cid) == spend



def test_schema_95_migration_adds_receipt_revisions_idempotently(tmp_path):
    from tessera_control.campaign_receipt_revisions import RECEIPT_REVISIONS_TABLE
    from tessera_control.migrations import LATEST_SCHEMA_VERSION, migrate_database
    from tessera_control.store import _connect, initialize_state

    state = tmp_path / "state"
    initialize_state(state)
    path = state / "tessera.sqlite3"
    assert LATEST_SCHEMA_VERSION == 100
    connection = _connect(path)
    try:
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (RECEIPT_REVISIONS_TABLE,),
        ).fetchone()
        events_before = connection.execute("SELECT count(*) FROM events").fetchone()[0]
        connection.execute(f"DROP TABLE {RECEIPT_REVISIONS_TABLE}")
        connection.execute("UPDATE schema_meta SET schema_version=94 WHERE singleton=1")
        connection.commit()
    finally:
        connection.close()
    assert migrate_database(path, _connect) == LATEST_SCHEMA_VERSION
    connection = _connect(path)
    try:
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (RECEIPT_REVISIONS_TABLE,),
        ).fetchone()
        assert connection.execute("SELECT count(*) FROM events").fetchone()[0] == events_before
        from tessera_control.campaign_receipt_revisions import create_receipt_revisions_schema

        create_receipt_revisions_schema(connection)
        triggers = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name=?",
                (RECEIPT_REVISIONS_TABLE,),
            )
        }
        assert "campaign_receipt_revisions_no_update" in triggers
        assert "campaign_receipt_revisions_no_delete" in triggers
    finally:
        connection.close()
