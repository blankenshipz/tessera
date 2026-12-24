"""P2-I: an attempt held only for its missing worker exit gets that report automatically.

The outcome is recorded, the provider confirmed the stop, but the worker's exit report was lost.
Control keeps the attempt listed to its executor (``late_importable``), the executor reports the
provider-confirmed exit alone, and the runner's ``_resume_exit_observed`` verifies and settles it.

Real stores, the real runner and the real executor over ``StoreControl`` on synthetic state
(``SaladWorld``); no network, no provider, no guardian.
"""

from __future__ import annotations

import json
import sqlite3

import pytest
from salad_campaign_fixture import HOLD, SaladWorld, salad_provider_reset  # noqa: F401
from test_campaign_salad_executor import config_for
from test_campaign_salad_settlement import CLEAN

from tessera_control import campaign_salad as driver_module
from tessera_control import campaign_salad_executor as module
from tessera_control.campaign_salad_commands import (
    EXIT_UNOBSERVED,
    SILENT_EXECUTOR,
    late_importable,
)
from tessera_control.store import Conflict

RESUMED = driver_module.EXIT_OBSERVED_RESUMED_EVENT
PROVIDER = "provider-group-1"


def _held(tmp_path, monkeypatch, **state):
    """A run whose outcome is recorded and whose exit report never reached control."""
    world = SaladWorld(tmp_path)
    world.to_route_started()
    monkeypatch.setattr(world, "observe_exit", lambda: None)
    world.run_to_outcome(guardian_final=CLEAN)
    # The group id the create receipt leaves on a real route (the double's stop omits it).
    _route(world, **{"provider_id": PROVIDER, **state})
    world.tick_until(lambda: world.attempt()["status"] == "unknown")
    assert world.salad()["waiting_reason"] == EXIT_UNOBSERVED
    assert world.status() == "blocked"
    return world


def _route(world, **changes):
    state = world.route_state()
    state.update(changes)
    state["revision"] += 1
    world._append("remote_execution.state", state, state["revision"])


class Executor:
    """The real executor over the world's stores, on a clock the test moves. It may never run a
    route or import anything here."""

    def __init__(self, tmp_path, world):
        self.now = [1000.0]
        self.control = module.StoreControl(world.env.state, world.worker)
        self.reports = []
        self.errors = []
        real = self.control.report_exited

        def report_exited(*args):
            self.reports.append(args)
            if self.errors:
                raise self.errors.pop(0)
            return real(*args)

        self.control.report_exited = report_exited

        def never(*_args, **_kwargs):
            raise AssertionError("a late exit report launches and imports nothing")

        self.control.mark_executing = self.control.upload_outputs = never
        self.control.record_outcome = self.control.acquire_lease = never
        self.executor = module.SaladCampaignExecutor(
            config_for(tmp_path / "executor"),
            world.profiles.profiles[0],
            self.control,
            worker_principal_id=world.worker["id"],
            route_runner=never,
            importer=never,
            sleep=lambda _s: None,
            clock=lambda: self.now[0],
        )

    def run(self, *, after=0.0):
        """One pass, ``after`` seconds later; its notes as (action, detail)."""
        self.now[0] += after
        return [(n["action"], n["detail"]) for n in self.executor.run_once()]


def _gate(world):
    """The row ``late_importable`` decides on, as the worker commands read it."""
    return dict(
        world.row(
            """SELECT sa.phase, sa.waiting_reason, a.status AS attempt_status,
            a.settled_cents AS attempt_settled_cents, g.status AS grant_status
            FROM campaign_salad_attempts sa JOIN campaign_stage_attempts a ON a.id=sa.attempt_id
            JOIN execution_grants g ON g.id=a.grant_id WHERE sa.attempt_id=?""",
            world.salad()["attempt_id"],
        )
    )


def _listed(world):
    attempt = world.salad()["attempt_id"]
    work = world.env.store.list_salad_work(world.worker)
    return next((item for item in work if item["attempt_id"] == attempt), None)


def _exits(world):
    return world.env.query(
        "SELECT * FROM execution_observations WHERE operation_id=? AND observed_state='exited'",
        world.salad()["operation_id"],
    )


def _count(world, table):
    return world.row(f"SELECT count(*) AS n FROM {table}")["n"]


def _assert_held(world):
    assert (world.phase(), world.salad()["waiting_reason"]) == ("unknown", EXIT_UNOBSERVED)
    assert world.attempt()["status"] == "unknown" and world.attempt()["settled_cents"] is None
    assert world.events(RESUMED) == []


# -- admission ------------------------------------------------------------------------------------


def test_an_attempt_without_its_exit_is_admitted_and_listed_for_that_report(tmp_path, monkeypatch):
    world = _held(tmp_path, monkeypatch)
    assert late_importable(_gate(world))
    item = _listed(world)
    assert (item["phase"], item["campaign_status"]) == ("unknown", "blocked")
    assert item["exit_unobserved"] is True


def test_a_silent_attempt_is_listed_without_the_exit_mark(tmp_path):
    world = SaladWorld(tmp_path)
    world.to_route_started()
    world.driver._unknown(world.attempt(), SILENT_EXECUTOR)
    assert late_importable(_gate(world))
    assert "exit_unobserved" not in _listed(world)


@pytest.mark.parametrize("reason", [SILENT_EXECUTOR, EXIT_UNOBSERVED])
def test_every_other_guard_of_the_late_import_still_refuses(reason):
    row = dict(
        phase="unknown",
        waiting_reason=reason,
        attempt_status="unknown",
        attempt_settled_cents=None,
        grant_status="active",
    )
    assert late_importable(row)
    assert late_importable(dict(row, grant_status="cancel_requested"))
    for change in (
        {"phase": "outcome_recorded"},
        {"waiting_reason": driver_module.ROUTE_UNCONFIRMED},
        {"waiting_reason": None},
        {"attempt_status": "running"},
        {"attempt_settled_cents": 0},
        {"grant_status": "reconciled"},
    ):
        assert not late_importable({**row, **change}), change


# -- end to end -----------------------------------------------------------------------------------


def test_the_late_exit_is_reported_and_the_attempt_settles_without_a_person(tmp_path, monkeypatch):
    world = _held(tmp_path, monkeypatch)
    before = world.salad()
    counts = {t: _count(world, t) for t in ("execution_grants", "execution_leases")}
    world.tick(3)  # the runner alone never invents the exit
    _assert_held(world)

    executor = Executor(tmp_path, world)
    assert ("late_exit_reported", "") in executor.run()
    (exit_row,) = _exits(world)
    assert (exit_row["provider_id"], exit_row["termination_confirmed"]) == (PROVIDER, 1)
    # The executor only reports: control's own verification is what moves the attempt.
    _assert_held(world)

    world.tick_until(lambda: world.events(RESUMED) != [])
    (event,) = world.events(RESUMED)
    assert (event["attempt_id"], event["verdict"]) == (before["attempt_id"], "ok")
    after = world.salad()
    assert after["attempt_id"] == before["attempt_id"]
    for name in ("live_receipt_digest", "manifest_id", "guardian_final_json", "route_id"):
        assert after[name] == before[name], name
    assert world.attempt()["failure_class"] is None

    # A clean guardian final settles at the guardian-bounded hold: nobody records a charge, and
    # nobody is asked to.
    world.tick_until(lambda: world.status() == "succeeded")
    settled = world.attempt()
    assert (settled["status"], world.phase()) == ("succeeded", "settled")
    assert settled["settled_cents"] == HOLD
    assert settled["settlement_basis"] == "guardian_bounded_hold"
    assert _count(world, "experiment_budget_entries") == 0
    asked = world.events("campaign.stage_awaiting_human")
    assert all(settled["admitted_attempt_id"] not in e.get("records", []) for e in asked)
    # One report, one resume, nothing new granted, leased or run.
    executor.run(after=module.LATE_EXIT_RETRY_SECONDS)
    assert len(executor.reports) == len(_exits(world)) == len(world.events(RESUMED)) == 1
    assert counts == {t: _count(world, t) for t in counts}


def test_a_lost_report_is_sent_again_after_a_pause_and_only_until_control_has_it(
    tmp_path, monkeypatch
):
    world = _held(tmp_path, monkeypatch)
    executor = Executor(tmp_path, world)
    executor.errors = [sqlite3.OperationalError("database is locked")]
    assert ("observation_failed", "OperationalError") in executor.run()
    executor.run(after=module.LATE_EXIT_RETRY_SECONDS - 1)
    assert len(executor.reports) == 1 and _exits(world) == []
    assert ("late_exit_reported", "") in executor.run(after=1)
    executor.run(after=module.LATE_EXIT_RETRY_SECONDS)
    assert len(executor.reports) == 2 and len(_exits(world)) == 1
    # A restarted executor repeats the same idempotent write: still one observation.
    restarted = Executor(tmp_path / "restarted", world)
    assert ("late_exit_reported", "") in restarted.run()
    assert len(_exits(world)) == 1
    world.tick_until(lambda: world.events(RESUMED) != [])


# -- guards ---------------------------------------------------------------------------------------


def test_a_refused_report_is_never_repeated_and_the_attempt_stays_held(tmp_path, monkeypatch):
    world = _held(tmp_path, monkeypatch)
    executor = Executor(tmp_path, world)
    executor.errors = [Conflict("Execution observation epoch is no longer current.")]
    assert ("observation_failed", "Conflict") in executor.run()
    for _ in range(3):
        executor.run(after=module.LATE_EXIT_RETRY_SECONDS)
    world.tick(2)
    assert len(executor.reports) == 1 and _exits(world) == []
    _assert_held(world)


def test_an_exit_the_provider_did_not_confirm_is_never_reported(tmp_path, monkeypatch):
    world = _held(tmp_path, monkeypatch, provider_id=None)
    executor = Executor(tmp_path, world)
    assert ("late_exit_held", "unproven") in executor.run()
    _route(world, provider_id=PROVIDER, termination_confirmed=False)
    assert ("late_exit_held", "unproven") in executor.run(after=module.LATE_EXIT_RETRY_SECONDS)
    # A moved allocation needs the provider's own later read of the stopped group (ADR 0149).
    _route(world, termination_confirmed=True, reallocated=True)
    assert ("late_exit_held", "unproven") in executor.run(after=module.LATE_EXIT_RETRY_SECONDS)
    world.tick(2)
    assert executor.reports == [] and _exits(world) == []
    _assert_held(world)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE execution_grants SET status='reconciled' "
        "WHERE id=(SELECT grant_id FROM campaign_stage_attempts WHERE id=?)",
        "UPDATE campaign_stage_attempts SET settled_cents=0 WHERE id=?",
    ],
    ids=["reconciled_grant", "settled_attempt"],
)
def test_a_reconciled_or_settled_attempt_is_never_touched(tmp_path, monkeypatch, sql):
    world = _held(tmp_path, monkeypatch)
    world.env.execute(sql, world.salad()["attempt_id"])
    assert not late_importable(_gate(world)) and _listed(world) is None
    executor = Executor(tmp_path, world)
    executor.run()
    world.driver.evidence_pass(world.runner._load(world.campaign_id))
    assert executor.reports == [] and _exits(world) == []
    assert world.phase() == "unknown" and world.events(RESUMED) == []


def test_the_recorded_outcome_is_replayed_but_never_replaced(tmp_path, monkeypatch):
    world = _held(tmp_path, monkeypatch)
    before = dict(world.salad())
    outcomes = len(world.events("campaign.salad_outcome_recorded"))
    receipt = json.loads(before["live_receipt_json"])

    def record(live_receipt):
        return world.env.store.record_salad_outcome(
            world.worker,
            before["attempt_id"],
            world.key("late-outcome"),
            dict(route_id=before["route_id"], live_receipt=live_receipt),
        )

    assert record(receipt)[1]["phase"] == "unknown"
    with pytest.raises(Conflict, match="already has a recorded outcome"):
        record(dict(receipt, status="failed", reason="another_run"))
    # Neither call wrote anything: the manifest link, the final and the revision are unchanged.
    assert dict(world.salad()) == before
    assert len(world.events("campaign.salad_outcome_recorded")) == outcomes


def test_the_resume_is_one_transaction(tmp_path, monkeypatch):
    world = _held(tmp_path, monkeypatch)
    Executor(tmp_path, world).run()
    before = dict(world.salad()), dict(world.attempt())
    store = world.runner.store
    real = store.record_runner_event

    def crash(connection, campaign, event_type, payload, *args, **kwargs):
        if event_type == RESUMED:
            raise RuntimeError("crash before the event is written")
        return real(connection, campaign, event_type, payload, *args, **kwargs)

    # The last write of the resume fails: the phase, the status and the stage roll back with it.
    with monkeypatch.context() as patch:
        patch.setattr(store, "record_runner_event", crash)
        with pytest.raises(RuntimeError, match="crash before"):
            world.driver.evidence_pass(world.runner._load(world.campaign_id))
    assert (dict(world.salad()), dict(world.attempt())) == before
    _assert_held(world)
    world.tick_until(lambda: world.events(RESUMED) != [])
    assert len(world.events(RESUMED)) == 1
