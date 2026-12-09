"""A normally completing Salad run's outputs are not late, and it measures and settles.

Regression: the live check always stops its own route when the run ends. After a verified run it
records that stop through its reduce-only worker cancel, which fences the grant
(``cancel_requested``, epoch moved) before the executor can import the sealed custody and upload
the outputs (custody seals only once the exact group is stopped, and ``_finish`` imports only on
``stop_confirmed``). ``ArtifactStore._late`` then marked every output late and derive refused
it, so the paid run could not be measured. ``SaladWorld.run_to_outcome`` uploads before the stop
and without the driver's cancel, which hid it; these tests replay the executor's real order:
driver cancel -> provider-confirmed stop -> upload and custody commit -> confirmed exit report
-> outcome.

Real stores and runner, temporary state, no network or provider.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta

from salad_campaign_fixture import SaladWorld, salad_provider_reset, salad_stage  # noqa: F401

from tessera_control.completion_output_lateness import REJUDGED_EVENT, RULE, assess_operation
from tessera_control.store import _connect, canonical_digest

METRIC = [{"name": "score", "path": "output.json", "json_pointer": "/score"}]
CONTENT = b'{"score": 1}'
COMPLETE = {"class": "execution_complete", "exception": None, "guardian_refusal": None}
# The guardian final the executor reads for a passed run after the import (``_finish``): the
# provider confirmed the exact group stopped and custody sealed, nothing failed or moved.
CLEAN_FINAL = {
    "status": "stopped",
    "reason": "exact_terminal_and_sealed",
    "orphan": False,
    "allocation_uncertain": False,
    "escalation_pending": False,
    "budget_fenced": False,
    "rate_unknown": False,
    "observed_at": "2026-12-04T19:18:45Z",
}
_DEFAULT = object()


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _world(tmp_path, *, stages: int = 1) -> SaladWorld:
    def build(env):
        return [salad_stage(env, f"g{i + 1}", metrics=METRIC) for i in range(stages)]

    world = SaladWorld(tmp_path, stages=build, spec_over={"budget_cap_cents": 60})
    world.runner.steps.monotonic = Clock()
    return world


def driver_cancel(world: SaladWorld) -> None:
    """The live check's own reduce-only route cancel (``SaladLiveSession.cancel``)."""
    from tessera_control.remote_execution import RemoteExecutionStore

    state = world.route_state()
    RemoteExecutionStore(world.env.state).worker_cancel(
        world.worker,
        state["id"],
        "salad-live-cancel-" + state["id"],
        expected_revision=state["revision"],
        proposal_digest=state["proposal_digest"],
    )


def operator_grant_cancel(world: SaladWorld) -> None:
    from tessera_control.execution import ExecutionStore

    grant = world.row(
        "SELECT id, revision FROM execution_grants WHERE id=?", world.attempt()["grant_id"]
    )
    body = {"expected_revision": grant["revision"]}
    ExecutionStore(world.env.state).revoke_execution_grant(
        world.human,
        grant["id"],
        world.key("grant-cancel"),
        canonical_digest(body),
        grant["revision"],
    )


def complete_in_production_order(
    world: SaladWorld, *, before_cancel=None, receipt_extra=None, guardian_final=_DEFAULT
):
    """The executor's real order for a verified pass (``campaign_salad_executor._finish``)."""
    row = world.salad()
    world.env.store.mark_salad_executing(world.worker, row["attempt_id"], world.key("executing"))
    world.claim("create")
    world.claim("start")
    if before_cancel is not None:
        before_cancel(world)
    driver_cancel(world)  # the live check's stop tail: fences the grant
    world.terminate_route()  # the provider confirmed the exact group stopped (custody sealed)
    manifest = world.upload_manifest(CONTENT, placed=True)  # _import_and_upload
    world.observe_exit()  # report_exited
    receipt = {
        "schema": "tessera.salad.live-check.v1",
        "status": "passed",
        "reason": "verified_journey",
        "stop_confirmed": True,
        "cancel_recorded": True,
        "cancel_cause": COMPLETE,
        "outputs": [
            {
                "name": "output.json",
                "sha256": hashlib.sha256(CONTENT).hexdigest(),
                "bytes": len(CONTENT),
            }
        ],
        **(receipt_extra or {}),
    }
    world.env.store.record_salad_outcome(
        world.worker,
        row["attempt_id"],
        world.key("outcome"),
        dict(
            route_id=row["route_id"],
            live_receipt=receipt,
            manifest_id=manifest["id"],
            provider_id="provider-group-1",
            estimated_exposure={"estimated_exposure_cents": 7},
            **(
                {"guardian_final": CLEAN_FINAL}
                if guardian_final is _DEFAULT
                else {}
                if guardian_final is None
                else {"guardian_final": guardian_final}
            ),
        ),
    )
    return manifest


def output_late(world: SaladWorld, manifest_id: str) -> tuple[int, int]:
    manifest = world.row(
        "SELECT late, artifacts_json FROM artifact_manifests WHERE id=?", manifest_id
    )
    (item,) = json.loads(manifest["artifacts_json"])
    artifact = world.row("SELECT late FROM artifacts WHERE id=?", item["id"])
    return artifact["late"], manifest["late"]


def measured(world: SaladWorld, stage: str = "g1") -> dict:
    (entry,) = [
        item
        for item in json.loads(world.attempt(stage)["measurements_json"] or "[]")
        if item["name"] == "score"
    ]
    return entry


def settle(world: SaladWorld) -> None:
    world.tick_until(lambda: world.phase("g1") == "awaiting_charge")
    world.record_charge(5)
    world.tick_until(lambda: world.phase("g1") == "settled")
    world.tick(4)


def pause(world: SaladWorld) -> None:
    revision = world.row("SELECT revision FROM campaigns WHERE id=?", world.campaign_id)
    body = {"expected_revision": revision["revision"], "reason": "look first"}
    status, result = world.env.store.pause_campaign(
        world.human, world.campaign_id, world.key("pause"), canonical_digest(body), body
    )
    assert status == 200 and result["paused"] is True


def assess(world: SaladWorld) -> dict:
    connection = _connect(world.env.state / "tessera.sqlite3")
    try:
        return assess_operation(connection, world.salad()["operation_id"])
    finally:
        connection.close()


# -- (a) the regression ----------------------------------------------------------------------


def test_the_driver_completion_stop_fences_the_grant_before_upload(tmp_path):
    """What production saw: the grant is ``cancel_requested`` with a moved epoch when the
    outputs are uploaded, so the upload-time judgement marks them late. No pause is involved."""
    world = _world(tmp_path)
    world.to_route_started()
    manifest = complete_in_production_order(world)
    grant = world.row(
        "SELECT status, epoch FROM execution_grants WHERE id=?", world.attempt()["grant_id"]
    )
    lease = world.row("SELECT epoch FROM execution_leases WHERE id=?", world.salad()["lease_id"])
    assert grant["status"] == "cancel_requested"
    assert grant["epoch"] > lease["epoch"]
    assert output_late(world, manifest["id"]) == (1, 1)  # judged at upload, as before
    steering = world.row(
        "SELECT paused FROM campaign_steering WHERE campaign_id=?", world.campaign_id
    )
    assert steering is None or not steering["paused"]  # a normal route stop is enough


def test_a_normal_completion_is_not_late_once_resolved_and_measures(tmp_path):
    """The fixed path: control's acceptance of the verified success re-judges the outputs
    before they are linked, so derive measures the metrics file and the stage settles."""
    world = _world(tmp_path)
    world.to_route_started()
    manifest = complete_in_production_order(world)
    world.tick_until(lambda: world.attempt()["status"] in {"resolved", "measured", "settled"})
    assert output_late(world, manifest["id"]) == (0, 0)
    settle(world)
    entry = measured(world)
    assert entry["value"] == 1 and entry["id"] is not None, world.dump()
    assert "derive_refusal" not in entry
    (event,) = world.events(REJUDGED_EVENT)
    assert event["rule"] == RULE and event["cause"] == "resolve"
    assert event["manifest_id"] == manifest["id"] and event["manifest_late_cleared"] is True
    held = world.env.query(
        "SELECT 1 FROM campaign_step_intents WHERE campaign_id=? AND error_class LIKE 'held:%'",
        world.campaign_id,
    )
    assert held == []


def test_a_derive_rejudges_a_run_resolved_before_the_rule(tmp_path, monkeypatch):
    """Rows stored and resolved before the rule (the live shape) are re-judged by the derive
    itself, so a replay measures them instead of recording them not recorded."""
    from tessera_control import completion_output_lateness as rule

    world = _world(tmp_path)
    world.to_route_started()
    original = rule.rejudge_operation
    with monkeypatch.context() as patch:
        patch.setattr(rule, "rejudge_operation", lambda *a, **k: {"verdict": "skipped"})
        manifest = complete_in_production_order(world)
        world.tick_until(lambda: world.attempt()["status"] in {"resolved", "measured"})
    assert rule.rejudge_operation is original
    settle(world)
    assert measured(world)["value"] == 1, world.dump()
    assert output_late(world, manifest["id"]) == (0, 0)
    assert [event["cause"] for event in world.events(REJUDGED_EVENT)] == ["derive"]


# -- what is never re-judged ----------------------------------------------------------------


def test_an_operator_cancel_before_the_stop_keeps_the_outputs_late(tmp_path):
    world = _world(tmp_path)
    world.to_route_started()
    manifest = complete_in_production_order(world, before_cancel=operator_grant_cancel)
    assert assess(world)["refusal"] in {"no_cancel_requested", "cancel_not_driver_completion"}
    world.tick(20)
    assert output_late(world, manifest["id"]) == (1, 1)
    assert world.events(REJUDGED_EVENT) == []


def test_a_cancel_that_is_not_the_completion_keeps_the_outputs_late(tmp_path):
    world = _world(tmp_path)
    world.to_route_started()
    manifest = complete_in_production_order(
        world, receipt_extra={"cancel_cause": {**COMPLETE, "class": "deadline"}}
    )
    assert assess(world)["refusal"] == "cancel_not_completion"
    world.tick(20)
    assert output_late(world, manifest["id"]) == (1, 1)


def test_a_stop_after_the_grant_expired_keeps_the_outputs_late(tmp_path):
    world = _world(tmp_path)
    world.to_route_started()
    past = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()

    def expire(world):
        world.env.execute(
            "UPDATE execution_grants SET expires_at=? WHERE id=?", past, world.attempt()["grant_id"]
        )

    manifest = complete_in_production_order(world, before_cancel=expire)
    world.tick(20)
    assert assess(world)["refusal"] == "fence_outside_grant_window"
    assert output_late(world, manifest["id"]) == (1, 1)
    assert world.events(REJUDGED_EVENT) == []


def test_an_upload_long_after_the_confirmed_exit_keeps_the_outputs_late(tmp_path):
    """The registration grace after control's recorded exit is the same bound as an expiry's."""
    world = _world(tmp_path)
    world.to_route_started()
    manifest = complete_in_production_order(world)
    late = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    world.env.execute(
        "UPDATE artifacts SET created_at=? WHERE operation_id=?",
        late,
        world.salad()["operation_id"],
    )
    world.tick(20)
    assert assess(world)["refusal"] == "registered_outside_grace"
    assert output_late(world, manifest["id"]) == (1, 1)
    assert world.events(REJUDGED_EVENT) == []


def test_no_recorded_guardian_final_keeps_the_outputs_late(tmp_path):
    """No positive record that the run ended clean: nothing is inferred from its absence."""
    world = _world(tmp_path)
    world.to_route_started()
    manifest = complete_in_production_order(world, guardian_final=None)
    world.tick(20)
    assert assess(world)["refusal"] == "guardian_final_missing"
    assert output_late(world, manifest["id"]) == (1, 1)
    assert world.events(REJUDGED_EVENT) == []


def test_a_platform_kill_first_keeps_the_outputs_late(tmp_path):
    """``[137, ...]`` is not a workload failure for ``nonzero_exit_codes``, but it is not a
    clean exit either: the rule requires every recorded exit code to be 0."""
    world = _world(tmp_path)
    world.to_route_started()
    killed = {
        **CLEAN_FINAL,
        "start_events": {
            "outcome": "read",
            "events": ["instance_started", "instance_exited"],
            "exit_codes": [137, 0],
            "machines": 1,
        },
    }
    manifest = complete_in_production_order(world, guardian_final=killed)
    world.tick(20)
    assert assess(world)["refusal"] == "exit_not_clean"
    assert output_late(world, manifest["id"]) == (1, 1)
    assert world.events(REJUDGED_EVENT) == []


def test_a_recorded_clean_exit_zero_is_accepted(tmp_path):
    world = _world(tmp_path)
    world.to_route_started()
    clean = {
        **CLEAN_FINAL,
        "start_events": {
            "outcome": "read",
            "events": ["instance_started", "instance_exited"],
            "exit_codes": [0],
            "machines": 1,
        },
    }
    manifest = complete_in_production_order(world, guardian_final=clean)
    world.tick_until(lambda: world.attempt()["status"] in {"resolved", "measured", "settled"})
    assert output_late(world, manifest["id"]) == (0, 0)


def test_a_final_that_is_not_a_clean_sealed_stop_keeps_the_outputs_late(tmp_path):
    world = _world(tmp_path)
    world.to_route_started()
    manifest = complete_in_production_order(
        world, guardian_final={**CLEAN_FINAL, "allocation_uncertain": True}
    )
    world.tick(20)
    assert assess(world)["refusal"] == "guardian_final_not_clean"
    assert output_late(world, manifest["id"]) == (1, 1)


def test_an_exit_after_the_grant_window_keeps_the_outputs_late(tmp_path):
    """The confirmed exit itself must fall at or before min(grant expiry, lease expiry)."""
    world = _world(tmp_path)
    world.to_route_started()
    manifest = complete_in_production_order(world)
    world.tick_until(lambda: world.attempt()["status"] in {"resolved", "measured", "settled"})
    # The run was resolved on time; now judge its stored rows as if the exit came after expiry.
    world.env.execute(
        "UPDATE artifacts SET late=1 WHERE operation_id=?", world.salad()["operation_id"]
    )
    world.env.execute("UPDATE artifact_manifests SET late=1 WHERE id=?", manifest["id"])
    lease = world.row(
        "SELECT expires_at FROM execution_leases WHERE id=?", world.salad()["lease_id"]
    )
    after = (
        datetime.fromisoformat(lease["expires_at"].replace("Z", "+00:00")) + timedelta(seconds=1)
    ).isoformat()
    world.env.execute(
        "UPDATE execution_observations SET observed_at=?, recorded_at=? WHERE lease_id=?"
        " AND observed_state='exited'",
        after,
        after,
        world.salad()["lease_id"],
    )
    assert assess(world)["refusal"] == "exit_outside_grant_window"


def test_an_upload_registered_before_the_fence_is_not_rejudged(tmp_path):
    """In production order the uploads follow the fence; a late file registered before it was
    late for some other reason, and the rule does not touch it."""
    world = _world(tmp_path)
    world.to_route_started()
    manifest = complete_in_production_order(world)
    world.tick_until(lambda: world.attempt()["status"] in {"resolved", "measured", "settled"})
    world.env.execute(
        "UPDATE artifacts SET late=1, created_at=? WHERE operation_id=?",
        (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
        world.salad()["operation_id"],
    )
    world.env.execute("UPDATE artifact_manifests SET late=1 WHERE id=?", manifest["id"])
    assert assess(world)["refusal"] == "registered_before_fence"


def test_unreadable_stored_data_refuses_instead_of_aborting(tmp_path):
    """Bad stored JSON is a closed refusal: the resolution transaction is never aborted."""
    world = _world(tmp_path)
    world.to_route_started()
    complete_in_production_order(world)
    operation_id = world.salad()["operation_id"]
    from tessera_control.campaign_completion_cancel import completion_evidence

    world.env.execute(
        "UPDATE artifact_manifests SET artifacts_json='[{\"x\": 1}]' WHERE id=?",
        world.salad()["manifest_id"],
    )
    connection = _connect(world.env.state / "tessera.sqlite3")
    try:
        assert completion_evidence(connection, operation_id) == (None, "stored_record_unreadable")
    finally:
        connection.close()
    assert assess(world)["refusal"] == "stored_record_unreadable"
    world.env.execute(
        "UPDATE campaign_salad_attempts SET guardian_final_json='{not json' WHERE operation_id=?",
        operation_id,
    )
    world.env.execute(
        "UPDATE campaign_salad_attempts SET live_receipt_json='{not json' WHERE operation_id=?",
        operation_id,
    )
    assert assess(world)["refusal"] == "live_receipt_unreadable"


# -- (e) a paused campaign still measures and settles, and reserves nothing new --------------


def test_a_paused_campaign_measures_and_settles_and_reserves_no_later_stage(tmp_path):
    world = _world(tmp_path, stages=2)
    world.to_awaiting_review()  # g1's lease is taken here
    pause(world)
    world.resolve_decisions()
    world.tick_until_phase("route_started")
    manifest = complete_in_production_order(world)
    settle(world)
    entry = measured(world)
    assert entry["value"] == 1 and "derive_refusal" not in entry, world.dump()
    assert output_late(world, manifest["id"]) == (0, 0)
    assert world.attempt("g2") is None, world.dump()
    stage = world.row(
        "SELECT status FROM campaign_stages WHERE campaign_id=? AND stage_key='g2'",
        world.campaign_id,
    )
    assert stage["status"] == "pending"
    assert world.status() == "running"
    assert world.row("SELECT paused FROM campaign_steering WHERE campaign_id=?", world.campaign_id)[
        "paused"
    ]
