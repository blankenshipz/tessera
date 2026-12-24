"""The recorded ``failure_origin``: attempt and stop events, the digest and the receipt."""

from __future__ import annotations

import copy
import json
import re
import shutil
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from campaign_fixture import Env
from campaign_runner_harness import World
from salad_campaign_fixture import SaladWorld, salad_provider_reset  # noqa: F401
from test_salad_moved_runtime_exit import observe

from tessera_control.campaign_failure_origin import (
    ATTEMPT_ORIGIN_EVENT,
    STOP_ORIGIN_EVENT,
    failure_origin,
    refusal_class,
    stop_origin_payload,
)
from tessera_control.campaign_infra_retry import is_infra_class
from tessera_control.campaign_models import (
    FAILURE_CLASSES,
    FAILURE_ORIGINS,
    SALAD_NOT_PASSED_SPLIT,
    STEP_REFUSED_SPLIT,
)
from tessera_control.campaign_receipts import build_receipt
from tessera_control.campaign_report import _FAILURES
from tessera_control.campaign_results_digest import campaign_digest
from tessera_control.campaign_runner import STORED_SPEC_REASONS
from tessera_control.experiments import ExperimentStore
from tessera_control.store import Conflict, Forbidden, NotFound, canonical_digest


def _connection(env: Env) -> sqlite3.Connection:
    connection = sqlite3.connect(env.state / "tessera.sqlite3")
    connection.row_factory = sqlite3.Row
    return connection


def _campaign(env: Env, campaign_id: str) -> dict:
    return dict(env.query("SELECT * FROM campaigns WHERE id=?", campaign_id)[0])


def _digest(env: Env, campaign_id: str) -> dict:
    connection = _connection(env)
    try:
        return campaign_digest(connection, _campaign(env, campaign_id))
    finally:
        connection.close()


def _receipt(env: Env, campaign_id: str) -> tuple[dict, str]:
    connection = _connection(env)
    try:
        campaign = _campaign(env, campaign_id)
        return build_receipt(connection, campaign, campaign["status"])
    finally:
        connection.close()


def _events(env: Env, event_type: str) -> list[dict]:
    return [
        json.loads(row["payload_json"])
        for row in env.query(
            "SELECT payload_json FROM events WHERE event_type=? ORDER BY cursor", event_type
        )
    ]


def _drop_origins(env: Env) -> None:
    """Make the campaign look like one that ended before the events existed."""
    for trigger in env.query(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='events'"
    ):
        env.execute(f"DROP TRIGGER {trigger['name']}")
    env.execute(
        "DELETE FROM events WHERE event_type IN (?,?)", ATTEMPT_ORIGIN_EVENT, STOP_ORIGIN_EVENT
    )


def _run(tmp_path, *scenarios) -> tuple[World, str]:
    world = World(tmp_path)
    world.scenarios = list(scenarios)
    campaign = world.env.submit()
    world.env.approve(campaign)
    world.tick_all(campaign["id"])
    return world, campaign["id"]


@pytest.fixture(scope="module")
def failed_run(tmp_path_factory) -> tuple[World, str]:
    """One real run whose first stage exits with an undeclared code; never written to."""
    return _run(tmp_path_factory.mktemp("failed"), (9, {"data.json": "{}"}))


@pytest.fixture
def failed(failed_run, tmp_path) -> tuple[SimpleNamespace, str]:
    """The run's control database, copied so each test may change its own."""
    world, campaign_id = failed_run
    env = copy.copy(world.env)
    env.state = tmp_path
    shutil.copy(world.env.state / "tessera.sqlite3", tmp_path)
    return SimpleNamespace(env=env), campaign_id


def test_a_failed_attempt_and_its_stop_reason_record_one_origin_each(failed):
    world, campaign_id = failed
    campaign = _campaign(world.env, campaign_id)
    assert campaign["status"] == "failed"
    (attempt,) = world.env.query(
        "SELECT * FROM campaign_stage_attempts WHERE status='failed_permanent'"
    )
    assert _events(world.env, ATTEMPT_ORIGIN_EVENT) == [
        {
            "campaign_id": campaign_id,
            "stage_key": attempt["stage_key"],
            "attempt": attempt["attempt"],
            "attempt_id": attempt["id"],
            "failure_class": "undeclared_exit_code",
            "failure_origin": "workload",
        }
    ]
    assert _events(world.env, STOP_ORIGIN_EVENT) == [
        {
            "campaign_id": campaign_id,
            "stop_reason": campaign["stop_reason"],
            "failure_origin": "workload",
        }
    ]


def test_a_success_records_no_origin(tmp_path):
    good = (0, {"data.json": json.dumps({"score": 1})})
    world, campaign_id = _run(tmp_path, good, good, good)
    assert _campaign(world.env, campaign_id)["status"] == "succeeded"
    assert _events(world.env, ATTEMPT_ORIGIN_EVENT) == []
    assert _events(world.env, STOP_ORIGIN_EVENT) == []
    receipt, _ = _receipt(world.env, campaign_id)
    assert "failure_origin" not in json.dumps(receipt)


@pytest.mark.parametrize(
    ("reason", "origin"),
    [
        ("budget_refused:s1", "spec"),
        ("runner_error:KeyError", "platform_bookkeeping"),
        ("settlement_mismatch", "platform_bookkeeping"),
        *((reason, "platform_bookkeeping") for reason in STORED_SPEC_REASONS),
        ("budget_overrun", "unknown"),
        ("stage_failed:s1:infra_container_killed", "infrastructure"),
        ("stage_failed:s1:not_started_exhausted", "infrastructure"),
        ("stage_failed:s1:free text", "unknown"),
        # Results and decisions, not failures.
        ("stop_rule:s1.score", None),
        ("cancel: no longer needed", None),
        ("stage_cancelled", None),
        (None, None),
    ],
)
def test_the_origin_of_a_stop_reason(tmp_path, reason, origin):
    env = Env(tmp_path)
    campaign = env.submit()
    env.execute("UPDATE campaigns SET stop_reason=?", reason)
    connection = _connection(env)
    try:
        payload = stop_origin_payload(connection, campaign["id"])
    finally:
        connection.close()
    assert origin is None or origin in FAILURE_ORIGINS
    assert (None if payload is None else payload["failure_origin"]) == origin


def _record_other(env: Env) -> None:
    """Replace the recorded origins with one the class map would not give."""
    rows = env.query(
        "SELECT * FROM events WHERE event_type IN (?,?) ORDER BY cursor",
        ATTEMPT_ORIGIN_EVENT,
        STOP_ORIGIN_EVENT,
    )
    assert len(rows) == 2
    for row in rows:
        payload = {**json.loads(row["payload_json"]), "failure_origin": "platform_bookkeeping"}
        env.execute(
            "INSERT INTO events (org_id, project_id, event_type, resource_revision, "
            "actor_principal_id, created_at, payload_json) VALUES (?,?,?,?,?,?,?)",
            row["org_id"],
            row["project_id"],
            row["event_type"],
            row["resource_revision"],
            row["actor_principal_id"],
            row["created_at"],
            json.dumps(payload),
        )


@pytest.mark.parametrize("source", ["receipt", "recorded_state"])
def test_the_digest_prefers_the_recorded_origin_and_falls_back(failed, source):
    world, campaign_id = failed
    env = world.env
    if source == "recorded_state":
        # A blocked campaign has no receipt to read.
        env.execute("UPDATE campaigns SET status='blocked'")

    def origins() -> tuple:
        found = _digest(env, campaign_id)
        assert found["source"] == source
        stage = next(s for s in found["stages"] if s["status"] == "failed")
        return found["failure_origin"], stage["failure_origin"]

    assert origins() == ("workload", "workload")
    _record_other(env)
    assert origins() == ("platform_bookkeeping", "platform_bookkeeping")
    # An event that describes an earlier failure of the attempt is not used.
    env.execute("UPDATE campaign_stage_attempts SET failure_class='budget_refused'")
    env.execute("UPDATE campaigns SET stop_reason='changed since'")
    assert "platform_bookkeeping" not in origins()
    env.execute("UPDATE campaign_stage_attempts SET failure_class='undeclared_exit_code'")
    _drop_origins(env)
    assert origins() == ("workload", "workload")


def test_the_receipt_carries_the_origin_only_when_recorded(failed):
    world, campaign_id = failed
    env = world.env
    (stored,) = env.query("SELECT * FROM campaign_receipts")
    written = json.loads(stored["receipt_json"])
    (attempt,) = (a for s in written["stages"] for a in s["attempts"])
    assert attempt["failure_origin"] == "workload"
    assert canonical_digest(written) == stored["receipt_digest"]
    with_origin, _ = _receipt(env, campaign_id)
    _drop_origins(env)
    without, digest = _receipt(env, campaign_id)
    assert "failure_origin" not in json.dumps(without)
    # The field is the only difference: a receipt without it has the bytes it always had.
    for stage in with_origin["stages"]:
        for item in stage["attempts"]:
            item.pop("failure_origin", None)
    assert json.dumps(with_origin) == json.dumps(without)
    assert canonical_digest(with_origin) == digest


# -- the former catch-all classes ----------------------------------------------------------------

BEGAN = {"custody_work_begun": True}
STOPPED = {"status": "stopped"}


@pytest.mark.parametrize(
    ("final", "receipt", "name", "origin"),
    [
        ({"stop_cause": "workload_failed:entry", "workload_exit_code": 3}, {},
         "salad_workload_exit_nonzero", "workload"),
        ({"stop_cause": "workload_failed:entry", "workload_exit_code": 137}, {},
         "salad_workload_killed", "unknown"),
        ({"stop_cause": "workload_failed:install"}, {}, "salad_workload_failed", "workload"),
        ({"stop_cause": "workload_failed:entry_timeout"}, {}, "salad_run_timeout", "spec"),
        ({"stop_cause": "workload_failed:custody"}, {}, "salad_runtime_failed", "unknown"),
        ({"stop_cause": "deadline"}, {}, "salad_run_timeout", "spec"),
        ({"stop_cause": "cost_cap"}, {}, "salad_cost_cap_reached", "spec"),
        # The guardian's stop killed the child: its exit code is not the cause.
        ({"stop_cause": "cost_cap", "workload_exit_code": 137}, {},
         "salad_cost_cap_reached", "spec"),
        ({"stop_cause": "total_cap"}, {}, "salad_total_cap_reached", "infrastructure"),
        ({"stop_cause": "allocation_changed"}, {}, "salad_allocation_changed", "infrastructure"),
        ({"stop_cause": "heartbeat_silence"}, {}, "salad_safety_stopped", "infrastructure"),
        ({"stop_cause": "start_silent"}, {}, "salad_start_failed", "infrastructure"),
        ({"stop_cause": "control_cancel"}, {}, "salad_control_cancelled", "unknown"),
        ({"stop_cause": "control_cancel"}, {"prestart_failure": {"class": "start_failed"}},
         "salad_launch_failed", "infrastructure"),
        ({}, {"create_rejection": {"status": 400}}, "salad_create_rejected", "unknown"),
        # A cause only the live receipt names is not evidence.
        ({}, {"guardian_stop_cause": "deadline"}, "salad_stop_cause_unrecorded", "unknown"),
        ({}, {}, "salad_stop_cause_unrecorded", "unknown"),
    ],
)  # fmt: skip
def test_a_salad_run_that_did_not_pass_gets_a_named_class(final, receipt, name, origin):
    found = observe({**STOPPED, **final}, {**BEGAN, **receipt})
    assert (found.outcome, found.failure_class) == ("failed_permanent", name), found
    assert failure_origin(name) == origin


def test_a_salad_class_and_its_origin_are_recorded_by_the_runner(tmp_path):
    from test_campaign_salad_settlement import run
    from test_salad_route_window import DEADLINE_FINAL

    world = SaladWorld(tmp_path)
    cut = {"running_seconds": 20, "limit": "running_cap"}
    run(world, dict(DEADLINE_FINAL, route_deadline=cut), passed=False)
    world.tick_until(lambda: world.status() == "failed")
    (event,) = _events(world.env, ATTEMPT_ORIGIN_EVENT)
    assert (event["failure_class"], event["failure_origin"]) == ("salad_run_timeout", "spec")
    assert world.attempt()["failure_class"] == "salad_run_timeout"


@pytest.mark.parametrize(
    ("error", "name", "origin"),
    [
        (Conflict, "step_refused_conflict", "unknown"),
        (Forbidden, "step_refused_forbidden", "spec"),
        (NotFound, "step_refused_record_missing", "platform_bookkeeping"),
    ],
)
def test_a_refused_step_records_a_named_class_and_origin(
    tmp_path, monkeypatch, error, name, origin
):
    def refusing(self, principal, *args, **kwargs):
        raise error("synthetic admit refusal")

    monkeypatch.setattr(ExperimentStore, "admit_attempt", refusing)
    world = World(tmp_path)
    campaign_id = world.env.submit()["id"]
    world.env.approve({"id": campaign_id, **_campaign(world.env, campaign_id)})
    # The issued grant keeps the campaign open; the failed stage is what is tested.
    world.tick_until(lambda: "failed" in world.stages(campaign_id).values(), worker=False)
    (event,) = _events(world.env, ATTEMPT_ORIGIN_EVENT)
    assert (event["failure_class"], event["failure_origin"]) == (name, origin)
    stage = next(s for s in _digest(world.env, campaign_id)["stages"] if s["status"] == "failed")
    assert (stage["failure_class"], stage["failure_origin"]) == (name, origin)


@pytest.mark.parametrize(
    ("error_class", "name"),
    [
        ("LicensedAdmissionRefused", "step_refused_data_policy"),
        ("WindowReleaseRefused", "step_refused_holdout"),
        ("LeaseFenced", "step_refused_lease_fenced"),
        ("settlement_unavailable", "step_refused_settlement"),
        # An intent recorded before the split, and a type nobody has classified.
        ("step_refused", "step_refused_unclassified"),
        ("SomethingNew", "step_refused_unclassified"),
    ],
)
def test_the_class_of_a_refusal_control_raised(error_class, name):
    assert refusal_class(error_class) == name


def test_every_split_class_is_declared_reported_and_never_retried():
    for name in (*SALAD_NOT_PASSED_SPLIT, *STEP_REFUSED_SPLIT):
        assert name in FAILURE_CLASSES and name in _FAILURES
        assert not is_infra_class(name)
    # Nothing in the control plane raises the old class, and every class raised is declared.
    source = Path(ExperimentStore.admit_attempt.__code__.co_filename).parent
    raised = {
        name
        for path in source.glob("campaign*.py")
        for name in re.findall(r'StepFailed\(\s*[^,()]+,\s*"(\w+)"', path.read_text())
    }
    named = {name if name in STEP_REFUSED_SPLIT else refusal_class(name) for name in raised}
    assert "step_refused" not in raised and named <= set(STEP_REFUSED_SPLIT)
    assert refusal_class("provider_unavailable") == "step_refused_operator_config"
    # The one place that raises it is the replay of a failed intent that recorded no class of
    # its own; it is a declared split class (checked above).
    raising = {
        path.name
        for path in source.glob("campaign*.py")
        if '"step_refused_unclassified"' in path.read_text() and "StepFailed(" in path.read_text()
    }
    assert raising == {"campaign_steps.py"}
    assert {"step_refused_spec_invalid", "step_refused_input_changed"} <= raised


@pytest.mark.parametrize("name", ["salad_not_passed", "step_refused"])
def test_a_record_with_a_former_catch_all_class_still_reads(failed, name):
    world, campaign_id = failed
    _drop_origins(world.env)
    world.env.execute("UPDATE campaigns SET status='blocked'")
    world.env.execute("UPDATE campaign_stage_attempts SET failure_class=?", name)
    stage = next(s for s in _digest(world.env, campaign_id)["stages"] if s["status"] == "failed")
    assert (stage["failure_class"], stage["failure_origin"]) == (name, "unknown")
