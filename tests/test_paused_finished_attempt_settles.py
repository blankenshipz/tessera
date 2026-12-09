"""A finished Salad attempt on a paused campaign measures and settles (ADR 0259).

Real stores and runner, a test-driven Salad executor, temporary state, no network. The
production shape: the route finished (``salad_verdict='ok'``), the output manifest is recorded,
``resolve_attempt`` and ``link_artifacts`` are done, and the campaign was paused after the
lease so the next stage is not reserved. A derive refusal that a replay can clear (a stale
revision, a placement not committed yet) is still held and replayed (ADR 0237/0253); one it
never can (a late or ineligible output, DESIGN 6.1) is recorded as not recorded with a closed
code, so the attempt measures and settles instead of waiting at ``held:5:Conflict``. The pause
still holds back every new reservation.
"""

from __future__ import annotations

import json

import pytest
from salad_campaign_fixture import SaladWorld, salad_provider_reset, salad_stage  # noqa: F401

from tessera_control import campaign_bookkeeping_hold as bookkeeping
from tessera_control.agent_stage_status import stage_status
from tessera_control.experiments import (
    RETAINED_OUTPUT_INELIGIBLE,
    RETAINED_OUTPUT_INTEGRITY_FAILED,
    RETAINED_OUTPUT_LATE,
    RETAINED_OUTPUT_NOT_PLACED,
    RETAINED_OUTPUT_PLACEMENT_MISMATCH,
    RETAINED_OUTPUT_UNAVAILABLE,
    RETAINED_VALUE_MISSING,
    ExperimentStore,
)
from tessera_control.project_artifact_retention import PROJECT_ARTIFACT_DEGRADED
from tessera_control.store import Conflict, StoreError, canonical_digest

METRIC = [{"name": "score", "path": "output.json", "json_pointer": "/score"}]


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _two_stages(env):
    return [salad_stage(env, "g1", metrics=METRIC), salad_stage(env, "g2", metrics=METRIC)]


def _world(tmp_path, *, placed: bool = True) -> tuple[SaladWorld, Clock]:
    world = SaladWorld(tmp_path, stages=_two_stages, spec_over={"budget_cap_cents": 60})
    clock = Clock()
    world.runner.steps.monotonic = clock
    if placed:  # the real executor commits its outputs to project custody
        upload = world.upload_manifest
        world.upload_manifest = lambda *a, **k: upload(*a, **{**k, "placed": True})
    return world, clock


def _pause(world: SaladWorld) -> None:
    revision = world.row("SELECT revision FROM campaigns WHERE id=?", world.campaign_id)
    body = {"expected_revision": revision["revision"], "reason": "look first"}
    status, result = world.env.store.pause_campaign(
        world.human, world.campaign_id, world.key("pause"), canonical_digest(body), body
    )
    assert status == 200 and result["paused"] is True


def _finished_while_paused(world: SaladWorld, *, late: bool = False) -> None:
    """Leased, paused, then the route finishes ok with its manifest recorded."""
    world.to_awaiting_review()  # the lease is taken here
    _pause(world)
    world.resolve_decisions()
    world.tick_until_phase("route_started")
    if late:  # the grant lapsed before the outputs were registered: the files are late
        world.grant_expiry_in_past()
    world.run_to_outcome()


def _derive_intents(world: SaladWorld) -> list:
    return world.env.query(
        "SELECT ordinal, status, error_class FROM campaign_step_intents "
        "WHERE campaign_id=? AND stage_key='g1' AND step='derive_measurement' ORDER BY ordinal",
        world.campaign_id,
    )


def _measured(world: SaladWorld) -> dict:
    (entry,) = [
        item
        for item in json.loads(world.attempt("g1")["measurements_json"] or "[]")
        if item["name"] == "score"
    ]
    return entry


def _settle(world: SaladWorld) -> None:
    world.tick_until(lambda: world.phase("g1") == "awaiting_charge")
    world.record_charge(5)
    world.tick_until(lambda: world.phase("g1") == "settled")
    world.tick(4)


def _next_stage_still_pending(world: SaladWorld) -> None:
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


def _refuse_once(monkeypatch, error: Exception) -> list[str]:
    """The first delegated derive is refused with ``error``; later ones run for real."""
    original = ExperimentStore.derive_output_measurement
    calls: list[str] = []

    def refusing(self, principal, *args, **kwargs):
        from tessera_control.campaign_delegation import CAMPAIGN_DELEGATION_KEY

        if CAMPAIGN_DELEGATION_KEY in principal:
            calls.append("derive")
            if len(calls) == 1:
                raise error
        return original(self, principal, *args, **kwargs)

    monkeypatch.setattr(ExperimentStore, "derive_output_measurement", refusing)
    return calls


# -- the derive refusals --------------------------------------------------------------


@pytest.mark.parametrize(
    ("message", "code"),
    [
        (RETAINED_VALUE_MISSING, "value_missing"),
        (RETAINED_OUTPUT_INELIGIBLE, "output_ineligible"),
        ("Output artifact is not linked to this attempt provenance.", "output_not_linked"),
        ("Experiment evidence artifact is not in this project.", "output_not_in_project"),
        (
            "Project artifact is reserved for deletion and cannot be referenced.",
            "output_reserved_for_deletion",
        ),
    ],
)
def test_a_derive_refusal_a_replay_cannot_change_is_not_held(message, code):
    assert bookkeeping.derive_refusal_code(message) == code
    assert not bookkeeping.is_holdable_refusal("derive_measurement", Conflict(message))
    # The same refusal of another bookkeeping step keeps ADR 0237's hold.
    assert bookkeeping.is_holdable_refusal("link_artifacts", Conflict(message))


@pytest.mark.parametrize(
    "error",
    [
        Conflict("Experiment attempt revision is no longer current."),
        Conflict("Admitted experiment attempt revision is no longer current."),
        Conflict(RETAINED_OUTPUT_NOT_PLACED),
        Conflict(RETAINED_OUTPUT_LATE),  # ADR 0260: a late output is held, never not-recorded
        Conflict(RETAINED_OUTPUT_INTEGRITY_FAILED),
        Conflict(RETAINED_OUTPUT_UNAVAILABLE),
        Conflict(RETAINED_OUTPUT_PLACEMENT_MISMATCH),
        Conflict(PROJECT_ARTIFACT_DEGRADED),
        Conflict("Project artifact retention metadata is unavailable."),
        StoreError("database is locked"),
    ],
)
def test_a_derive_refusal_a_replay_may_clear_is_still_held(error):
    assert bookkeeping.derive_refusal_code(str(error)) is None
    assert bookkeeping.is_holdable_refusal("derive_measurement", error)


# -- the production shape: finished, verified, manifest recorded, paused ---------------


def test_a_finished_attempt_on_a_paused_campaign_measures_and_settles(tmp_path):
    world, _clock = _world(tmp_path)
    _finished_while_paused(world)
    world.tick_until(lambda: world.attempt("g1")["status"] in {"measured", "reconciled"})
    entry = _measured(world)
    assert entry["value"] == 1 and entry["id"], world.dump()
    _settle(world)
    attempt = world.attempt("g1")
    assert attempt["settled_cents"] == 5 and attempt["status"] == "succeeded", world.dump()
    _next_stage_still_pending(world)
    assert [e for e in world.events("campaign.stage_waiting_paused") if e["stage_key"] == "g2"]


def test_a_stale_revision_on_a_paused_campaign_is_rebuilt_and_measures(tmp_path, monkeypatch):
    world, _clock = _world(tmp_path)
    calls = _refuse_once(monkeypatch, Conflict("Experiment attempt revision is no longer current."))
    _finished_while_paused(world)
    world.tick_until(lambda: world.attempt("g1")["status"] in {"measured", "reconciled"})
    assert _measured(world)["value"] == 1 and len(calls) == 2, world.dump()
    statuses = [row["status"] for row in _derive_intents(world)]
    assert statuses == ["abandoned", "done"]  # ADR 0237: rebuilt once, at once
    _settle(world)
    _next_stage_still_pending(world)


def test_a_late_output_stays_held_and_visible_and_is_never_recorded_missing(tmp_path):
    """The production ``held:5:Conflict``: a late metrics file the completion-output rule does
    not re-judge (here: the grant expired before the upload) is never settled as a permanent
    failure. Its derive stays held past the replay bound, shows as
    ``bookkeeping_needs_operator`` in stage status, nothing is recorded as not recorded, the
    hold stays held and the attempt stays ``resolved`` (ADR 0260; addendum item 2)."""
    world, clock = _world(tmp_path)
    _finished_while_paused(world, late=True)
    for _ in range(80):
        world.tick()
        clock.now += bookkeeping.MAX_HELD_BACKOFF_SECONDS + 1
        held = [r for r in _derive_intents(world) if (r["error_class"] or "").startswith("held:")]
        if held and bookkeeping.held_count(held[0]["error_class"]) >= bookkeeping.HELD_REPLAY_LIMIT:
            break
    else:
        raise AssertionError("derive never reached its bound\n" + world.dump())
    world.tick(5)
    late = world.row(
        "SELECT late FROM artifacts WHERE relative_path='output.json' AND project_id="
        "(SELECT project_id FROM campaigns WHERE id=?)",
        world.campaign_id,
    )
    assert late["late"] == 1
    attempt = world.attempt("g1")
    assert attempt["status"] == "resolved", world.dump()
    assert attempt["failure_class"] != "metrics_incomplete"
    assert attempt["settled_cents"] in (None, 0)
    assert not [
        item
        for item in json.loads(attempt["measurements_json"] or "[]")
        if item.get("derive_refusal") or (item["name"] == "score" and item.get("id") is None)
    ]
    intents = _derive_intents(world)
    assert not any(row["status"] == "failed" for row in intents), world.dump()
    assert world.events(bookkeeping.NEEDS_OPERATOR_EVENT)
    with world.env.store.runner_connection() as connection:
        campaign = connection.execute(
            "SELECT * FROM campaigns WHERE id=?", (world.campaign_id,)
        ).fetchone()
        status = stage_status(connection, dict(campaign))
    (g1,) = [s for s in status["stages"] if s["stage_key"] == "g1"]
    (held,) = g1["latest_attempt"]["bookkeeping_held"]
    assert held["step"] == "derive_measurement" and held["needs_operator"] is True
    _next_stage_still_pending(world)


def test_a_held_derive_past_its_bound_is_visible_in_stage_status(tmp_path):
    """A placement that never commits is still held (a retry may clear it), and stage status
    names the held step instead of an empty ``waiting_reason``."""
    world, clock = _world(tmp_path, placed=False)
    _finished_while_paused(world)
    for _ in range(80):
        world.tick()
        clock.now += bookkeeping.MAX_HELD_BACKOFF_SECONDS + 1
        held = [r for r in _derive_intents(world) if (r["error_class"] or "").startswith("held:")]
        if held and bookkeeping.held_count(held[0]["error_class"]) >= bookkeeping.HELD_REPLAY_LIMIT:
            break
    else:
        raise AssertionError("derive never reached its bound\n" + world.dump())
    assert world.attempt("g1")["status"] == "resolved"
    with world.env.store.runner_connection() as connection:
        campaign = connection.execute(
            "SELECT * FROM campaigns WHERE id=?", (world.campaign_id,)
        ).fetchone()
        status = stage_status(connection, dict(campaign))
    (g1,) = [s for s in status["stages"] if s["stage_key"] == "g1"]
    latest = g1["latest_attempt"]
    assert latest["bookkeeping_held"] == [
        {
            "step": "derive_measurement",
            "slot": 0,
            "held_class": "conflict",
            "held_tries": bookkeeping.HELD_REPLAY_LIMIT,
            "needs_operator": True,
        }
    ]
    if latest["phase"] is None or not world.salad("g1")["waiting_reason"]:
        assert latest["waiting_reason"] == "bookkeeping_needs_operator:derive_measurement"
    _next_stage_still_pending(world)
