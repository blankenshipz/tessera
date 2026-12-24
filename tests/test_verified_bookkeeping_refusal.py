"""A refused bookkeeping step after verification holds a verified run, never fails it (ADR 0237).

Real stores, runner and a fake worker on temporary state. Each post-verification step's store
call is made to refuse (``Conflict``) through the delegated path; the attempt must stay active
(the stage ``running``, the outputs where they are), a single Conflict must be rebuilt and
replayed at once, a persistent refusal must reach a named needs-operator state after the bound,
and the owner's replay must complete the stage. A refusal before verification still fails.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

import pytest
from campaign_runner_harness import World, dump, stage_spec

from tessera_control import campaign_bookkeeping_hold as bookkeeping
from tessera_control import campaign_stuck
from tessera_control.artifact_custody import ArtifactCustodyStore
from tessera_control.artifact_dispositions import ArtifactDispositionStore
from tessera_control.artifact_lineage import ArtifactLineageStore
from tessera_control.campaign_delegation import CAMPAIGN_DELEGATION_KEY
from tessera_control.campaign_runner import CampaignRunner
from tessera_control.execution import ExecutionStore
from tessera_control.experiments import ExperimentStore
from tessera_control.store import Conflict, Forbidden, StoreError, _connect, canonical_digest

# step -> (store class, method the delegated step calls)
STEP_CALLS = {
    "record_disposition": (ArtifactDispositionStore, "record_disposition"),
    "custody_release": (ArtifactCustodyStore, "record_release"),
    "resolve_attempt": (ExperimentStore, "resolve_admitted_attempt"),
    "link_artifacts": (ExperimentStore, "link_attempt_artifacts"),
    "reconcile_grant": (ExecutionStore, "reconcile_execution_grant"),
    "register_lineage_node": (ArtifactLineageStore, "register_node"),
    "record_lineage_edge": (ArtifactLineageStore, "record_edge"),
}
# The brief's ``release_manifest`` is its two steps, disposition then custody release.
STEPS = sorted(STEP_CALLS)
ACTIVE_AFTER_EXIT = {"exited", "collected", "resolved", "measured", "reconciled"}


class Clock:
    """The step executor's monotonic clock, moved past each held backoff by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _refuse(monkeypatch, step: str, times: int | None, error=Conflict):
    """Make the step's store call refuse ``times`` times (None: always); returns the log."""
    cls, name = STEP_CALLS[step]
    original = getattr(cls, name)
    calls: list[str] = []

    def refusing(self, principal, *args, **kwargs):
        if CAMPAIGN_DELEGATION_KEY in principal:
            calls.append(step)
            if times is None or len(calls) <= times:
                raise error(f"synthetic {step} refusal")
        return original(self, principal, *args, **kwargs)

    monkeypatch.setattr(cls, name, refusing)
    return calls


def _world(tmp_path) -> tuple[World, str, Clock]:
    world = World(tmp_path)
    clock = Clock()
    world.runner.steps.monotonic = clock
    spec = world.env.spec()
    spec["stages"] = spec["stages"][:1]  # one stage, s1 (outputs, a metric, a snapshot input)
    campaign = world.campaign(spec)
    return world, campaign["id"], clock


def _attempt(world: World, cid: str):
    (attempt,) = world.attempts(cid)
    return attempt


def _held(world: World, cid: str, step: str) -> list:
    return world.env.query(
        "SELECT * FROM campaign_step_intents WHERE campaign_id=? AND step=? "
        "AND status='pending' AND error_class LIKE 'held:%'",
        cid,
        step,
    )


def _tick_held(world: World, cid: str, clock: Clock, step: str, tries: int) -> None:
    """Drive until the step is held at ``tries``, moving the clock past each backoff."""
    for _ in range(400):
        world.runner.tick()
        world.poller.run(max_cycles=1)
        held = _held(world, cid, step)
        if held and bookkeeping.held_count(held[0]["error_class"]) >= tries:
            return
        clock.now += bookkeeping.MAX_HELD_BACKOFF_SECONDS + 1
        assert world.status(cid) not in {"failed", "stopped"}, dump(world, cid)
    raise AssertionError(f"{step} never held at {tries}\n" + dump(world, cid))


def _assert_held_not_failed(world: World, cid: str) -> None:
    attempt = _attempt(world, cid)
    assert attempt["status"] in ACTIVE_AFTER_EXIT, dump(world, cid)
    assert attempt["status"] != "failed_permanent"
    assert world.stages(cid) == {"s1": "running"}
    assert world.status(cid) == "running"
    # The outputs stay resolvable: the manifest and its files are where the run left them.
    assert attempt["manifest_id"] is not None
    manifest = world.row("SELECT * FROM artifact_manifests WHERE id=?", attempt["manifest_id"])
    assert manifest is not None and json.loads(manifest["artifacts_json"])
    # The hold is neither freed nor settled by the hold itself (reconcile_grant settles).
    if attempt["status"] != "reconciled":
        assert attempt["settled_cents"] is None


@pytest.mark.parametrize("step", STEPS)
def test_a_single_conflict_on_a_verified_attempt_is_rebuilt_and_replayed_once(
    tmp_path, monkeypatch, step
):
    world, cid, _clock = _world(tmp_path)
    calls = _refuse(monkeypatch, step, times=1)
    world.tick_all(cid)
    assert world.status(cid) == "succeeded", dump(world, cid)
    assert world.stages(cid) == {"s1": "succeeded"}
    assert _attempt(world, cid)["status"] == "succeeded"
    assert len(calls) >= 2  # refused once, then the rebuilt request went through
    intents = world.env.query(
        "SELECT status, ordinal FROM campaign_step_intents WHERE campaign_id=? AND step=? "
        "ORDER BY ordinal",
        cid,
        step,
    )
    abandoned = [i for i in intents if i["status"] == "abandoned"]
    assert len(abandoned) == 1
    assert any(
        i["status"] == "done" and i["ordinal"] >= bookkeeping.REBUILD_STRIDE for i in intents
    )
    assert world.events_of(bookkeeping.HELD_EVENT) == []
    assert not [i for i in intents if i["status"] == "failed"]


def test_a_real_revision_move_before_resolution_is_rebuilt_with_the_fresh_revision(
    tmp_path, monkeypatch
):
    world, cid, _clock = _world(tmp_path)
    original = ExperimentStore.resolve_admitted_attempt
    moved: list[int] = []

    def other_writer(self, principal, attempt_id, key, digest, payload):
        if not moved:
            # Another writer moves the admitted attempt's revision just before the call.
            world.env.execute(
                "UPDATE research_experiment_admitted_attempts SET revision=revision+1 WHERE id=?",
                attempt_id,
            )
            moved.append(payload["expected_revision"])
        return original(self, principal, attempt_id, key, digest, payload)

    monkeypatch.setattr(ExperimentStore, "resolve_admitted_attempt", other_writer)
    world.tick_all(cid)
    assert moved, "the resolution step never ran"
    assert world.status(cid) == "succeeded", dump(world, cid)
    assert _attempt(world, cid)["status"] == "succeeded"


@pytest.mark.parametrize("step", STEPS)
def test_a_persistent_refusal_is_held_then_needs_operator_and_the_owner_replay_completes(
    tmp_path, monkeypatch, step
):
    world, cid, clock = _world(tmp_path)
    _refuse(monkeypatch, step, times=None)
    _tick_held(world, cid, clock, step, 1)
    _assert_held_not_failed(world, cid)
    held = world.events_of(bookkeeping.HELD_EVENT)
    assert held and held[0]["payload"]["step"] == step

    # Automatic replays with backoff, then the bound: needs operator, and no further calls.
    _tick_held(world, cid, clock, step, bookkeeping.HELD_REPLAY_LIMIT)
    for _ in range(5):
        clock.now += bookkeeping.MAX_HELD_BACKOFF_SECONDS + 1
        world.runner.tick()
    (intent,) = _held(world, cid, step)
    assert bookkeeping.held_count(intent["error_class"]) == bookkeeping.HELD_REPLAY_LIMIT
    _assert_held_not_failed(world, cid)
    needs = [e["payload"] for e in world.events_of(bookkeeping.NEEDS_OPERATOR_EVENT)]
    assert len(needs) == 1
    assert needs[0]["needs_operator"] == f"needs operator: bookkeeping {step} refused Conflict"

    # The stuck detector names it at once, with its own suggested action.
    attempt = _attempt(world, cid)
    connection = _connect(world.env.store.database_path)
    try:
        campaign = connection.execute("SELECT * FROM campaigns WHERE id=?", (cid,)).fetchone()
        found = campaign_stuck.detect(
            connection,
            campaign["org_id"],
            campaign["project_id"],
            campaign_stuck.get_settings(connection, campaign["org_id"], campaign["project_id"]),
            datetime.now(UTC),
        )
    finally:
        connection.close()
    held_findings = [f for f in found if f["evidence"].get("bookkeeping_held")]
    assert len(held_findings) == 1
    assert held_findings[0]["suggested_action"] == bookkeeping.SUGGESTED_ACTION
    assert held_findings[0]["evidence"]["attempt_id"] == attempt["id"]
    assert held_findings[0]["evidence"]["needs_operator"] == needs[0]["needs_operator"]

    # The operator exit: the cause is fixed, the owner asks for one replay, the stage completes.
    monkeypatch.undo()
    world.runner.steps.monotonic = clock
    body = {"stage_key": "s1", "attempt": attempt["attempt"], "reason": "guard fixed"}
    status, response = world.env.store.replay_bookkeeping(
        world.env.human(), cid, "replay-1", canonical_digest(body), body
    )
    assert status == 200 and response["requested"], response
    world.tick_all(cid)
    assert world.status(cid) == "succeeded", dump(world, cid)
    assert world.stages(cid) == {"s1": "succeeded"}
    assert _attempt(world, cid)["status"] == "succeeded"
    outputs = world.env.query(
        "SELECT * FROM campaign_stage_io WHERE campaign_id=? AND direction='output'", cid
    )
    assert outputs


def test_the_owner_replay_is_refused_while_the_runner_still_replays(tmp_path, monkeypatch):
    world, cid, clock = _world(tmp_path)
    _refuse(monkeypatch, "link_artifacts", times=None)
    _tick_held(world, cid, clock, "link_artifacts", 1)
    body = {"stage_key": "s1", "attempt": 1, "reason": "too early"}
    with pytest.raises(Conflict):
        world.env.store.replay_bookkeeping(
            world.env.human(), cid, "replay-early", canonical_digest(body), body
        )
    with pytest.raises(Forbidden):
        world.env.store.replay_bookkeeping(
            world.env.agent(), cid, "replay-agent", canonical_digest(body), body
        )


def test_a_real_authority_refusal_on_a_verified_attempt_is_held(tmp_path, monkeypatch):
    world, cid, clock = _world(tmp_path)
    _refuse(monkeypatch, "link_artifacts", times=None, error=Forbidden)
    _tick_held(world, cid, clock, "link_artifacts", 1)
    _assert_held_not_failed(world, cid)
    (intent,) = _held(world, cid, "link_artifacts")
    assert bookkeeping.held_class(intent["error_class"]) == "Forbidden"


def test_a_refusal_before_verification_still_fails_the_attempt(tmp_path, monkeypatch):
    world, cid, _clock = _world(tmp_path)
    original = ExperimentStore.admit_attempt

    def refusing(self, principal, *args, **kwargs):
        raise Conflict("synthetic admit refusal")

    monkeypatch.setattr(ExperimentStore, "admit_attempt", refusing)
    world.tick_until(lambda: world.stages(cid)["s1"] == "failed", worker=False)
    attempt = _attempt(world, cid)
    assert (
        attempt["status"] == "failed_permanent"
        and attempt["failure_class"] == "step_refused_conflict"
    )
    assert world.stages(cid)["s1"] == "failed"
    assert world.events_of(bookkeeping.HELD_EVENT) == []
    assert original is not None


def test_a_refused_resolution_of_a_failed_run_still_fails_the_attempt(tmp_path, monkeypatch):
    """A run that exited but did not pass is not verified: its refusal fails it as before."""
    world, cid, _clock = _world(tmp_path)
    world.default_scenario = (3, {"data.json": json.dumps({"score": 3})})
    _refuse(monkeypatch, "resolve_attempt", times=None)
    world.tick_all(cid)
    attempts = world.attempts(cid)
    assert attempts and all(a["status"] == "failed_permanent" for a in attempts), dump(world, cid)
    assert attempts[-1]["failure_class"] == "step_refused_conflict"
    assert world.events_of(bookkeeping.HELD_EVENT) == []


def test_stage_spec_default_has_outputs_and_a_snapshot_input(tmp_path):
    """Guards the scenario: the default stage links artifacts and records lineage."""
    world = World(tmp_path)
    spec = stage_spec(world.env, "s1")
    assert spec["output_paths"] and spec["inputs"][0]["kind"] == "snapshot"


def test_the_replay_route_is_served_over_http_and_refuses_while_replaying(tmp_path, monkeypatch):
    world, cid, clock = _world(tmp_path)
    _refuse(monkeypatch, "link_artifacts", times=None)
    _tick_held(world, cid, clock, "link_artifacts", 1)
    world.env.human()  # issues the owner's human_session credential
    response = world.channel.client.post(
        f"/campaigns/{cid}/replay-bookkeeping",
        json={"stage_key": "s1", "attempt": 1, "reason": "too early"},
        headers={
            "Authorization": "Bearer synthetic-human-token-" + "x" * 30,
            "Idempotency-Key": "replay-http-1",
        },
    )
    assert response.status_code == 409, response.text
    assert world.events_of(bookkeeping.REPLAY_REQUEST_EVENT) == []


def test_the_reduce_only_abandon_cancels_the_held_stage_and_keeps_the_artifacts(
    tmp_path, monkeypatch
):
    world, cid, clock = _world(tmp_path)
    _refuse(monkeypatch, "register_lineage_node", times=None)
    _tick_held(world, cid, clock, "register_lineage_node", 1)
    attempt = _attempt(world, cid)
    current = world.row("SELECT revision FROM campaigns WHERE id=?", cid)
    body = {"expected_revision": current["revision"], "reason": "abandon held bookkeeping"}
    status, _ = world.env.store.cancel_campaign_stage(
        world.env.human(), cid, "s1", "abandon-1", canonical_digest(body), body
    )
    assert status == 200
    world.tick_all(cid)
    after = _attempt(world, cid)
    assert after["status"] == "cancelled", dump(world, cid)
    assert after["settled_cents"] is not None  # the grant was unwound and settled
    assert world.stages(cid)["s1"] in {"cancelled", "skipped"}
    # Nothing is deleted: the manifest the run produced is still there.
    assert world.row("SELECT id FROM artifact_manifests WHERE id=?", attempt["manifest_id"])


def _no_failed_intents(world: World, cid: str) -> None:
    failed = world.env.query(
        "SELECT step, error_class FROM campaign_step_intents WHERE campaign_id=? "
        "AND status='failed'",
        cid,
    )
    assert not failed, dump(world, cid)


def test_a_store_error_refusal_on_a_verified_attempt_is_held(tmp_path, monkeypatch):
    world, cid, clock = _world(tmp_path)
    _refuse(monkeypatch, "custody_release", times=None, error=StoreError)
    _tick_held(world, cid, clock, "custody_release", 1)
    _assert_held_not_failed(world, cid)
    (intent,) = _held(world, cid, "custody_release")
    assert bookkeeping.held_class(intent["error_class"]) == "StoreError"


def test_a_locked_database_in_the_verified_check_defers_instead_of_failing(tmp_path, monkeypatch):
    """A temporary fault while asking "is it verified?" is no answer: the step is deferred
    and retried, and the verified run is never failed for it."""
    world, cid, clock = _world(tmp_path)
    _refuse(monkeypatch, "link_artifacts", times=None)
    original = CampaignRunner._cancel_overrides_success
    locked: list[int] = []

    def flaky(self, attempt):
        if len(locked) < 2:
            locked.append(1)
            raise sqlite3.OperationalError("database is locked")
        return original(self, attempt)

    monkeypatch.setattr(CampaignRunner, "_cancel_overrides_success", flaky)
    world.tick_until(lambda: len(locked) >= 2)
    attempt = _attempt(world, cid)
    assert attempt["status"] != "failed_permanent", dump(world, cid)
    assert world.stages(cid) == {"s1": "running"}
    _no_failed_intents(world, cid)
    # Once the database answers, the refusal is held as usual (and still not failed).
    _tick_held(world, cid, clock, "link_artifacts", 1)
    _assert_held_not_failed(world, cid)
    _no_failed_intents(world, cid)


def _move_revision(world: World, cid: str) -> None:
    world.env.execute(
        "UPDATE research_experiment_admitted_attempts SET revision=revision+1 WHERE id=?",
        _attempt(world, cid)["admitted_attempt_id"],
    )


def test_a_held_step_whose_request_changes_is_rebuilt_and_keeps_its_held_count(
    tmp_path, monkeypatch
):
    world, cid, clock = _world(tmp_path)
    _refuse(monkeypatch, "resolve_attempt", times=None)
    _tick_held(world, cid, clock, "resolve_attempt", 1)
    (first,) = _held(world, cid, "resolve_attempt")
    _move_revision(world, cid)  # the held request is now stale
    _tick_held(world, cid, clock, "resolve_attempt", 2)
    (rebuilt,) = _held(world, cid, "resolve_attempt")
    assert rebuilt["id"] != first["id"]
    assert rebuilt["ordinal"] == first["ordinal"] + bookkeeping.REBUILD_STRIDE
    assert bookkeeping.held_count(rebuilt["error_class"]) == 2  # carried, not reset
    stale = world.row("SELECT status FROM campaign_step_intents WHERE id=?", first["id"])
    assert stale["status"] == "abandoned"
    _assert_held_not_failed(world, cid)
    _no_failed_intents(world, cid)


def test_a_held_intent_settled_concurrently_during_a_rebuild_defers_instead_of_failing(
    tmp_path, monkeypatch
):
    """Another runner settles the held intent between this run's checks and its rebuild: the
    step is deferred to the next pass, never failed."""
    world, cid, clock = _world(tmp_path)
    _refuse(monkeypatch, "resolve_attempt", times=None)
    _tick_held(world, cid, clock, "resolve_attempt", 1)
    (first,) = _held(world, cid, "resolve_attempt")
    original = CampaignRunner._cancel_overrides_success
    raced: list[int] = []

    def racing(self, attempt):
        if not raced:
            raced.append(1)
            world.env.execute(
                "UPDATE campaign_step_intents SET status='abandoned' WHERE id=?", first["id"]
            )
        return original(self, attempt)

    monkeypatch.setattr(CampaignRunner, "_cancel_overrides_success", racing)
    _move_revision(world, cid)
    world.tick_until(lambda: bool(raced))
    assert _attempt(world, cid)["status"] != "failed_permanent", dump(world, cid)
    _no_failed_intents(world, cid)
    # The next pass continues past the settled intent, still held, never failed.
    _tick_held(world, cid, clock, "resolve_attempt", 2)
    _assert_held_not_failed(world, cid)
    _no_failed_intents(world, cid)
