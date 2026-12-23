"""One transient failure at finish time never becomes a permanent outcome (Salad audit
2026-12-21, P1-4 to P1-8 and P1-10). Isolated fakes only: no guardian, network or database."""

from __future__ import annotations

import sqlite3

import pytest
from test_campaign_salad_executor import RECEIPT, Harness, item, route_state
from test_salad_completion_tail_retries import (
    FinishControl,
    GroupStopControl,
    _Never,
    guardian_status,
)

from tessera_control import campaign_salad_executor as module
from tessera_control.salad_live_check import RUNNING_CANCEL_PREFIX, _write_receipt
from tessera_control.salad_safety_service import ServiceUnavailable
from tessera_control.salad_termination import first_confirmed_stop
from tessera_control.store import Conflict

FAILED = {
    "schema": "tessera.salad.live-check.v1",
    "status": "failed",
    "reason": "workload_failed",
    "stop_confirmed": True,
    "provider_stop_confirmed": True,
}


def executing(h, receipt):
    """The attempt is ``executing`` with its child's receipt on disk; each pass finishes it."""
    receipts = h.executor._route_dir("route_1") / "receipts"
    receipts.mkdir(mode=0o700, parents=True)
    (receipts.parent / "outputs").mkdir(mode=0o700)
    _write_receipt(receipts, receipt)
    h.control.items = [item("executing")]
    return h


def passes(h, count, *, seconds=0.0):
    now = [h.executor.clock()]
    h.executor.clock = lambda: now[0]
    actions = []
    for _ in range(count):
        if "record_outcome" in h.names():
            break
        actions += h.executor.run_once()
        now[0] += seconds
    return actions


def names(actions):
    return [a["action"] for a in actions]


def outcome(control):
    (call,) = [c for c in control.calls if c[0] == "record_outcome"]
    return call[2]


# --- P1-4: a failed run waits for a usable guardian final --------------------------------------


@pytest.mark.parametrize(
    "first", [TimeoutError("timed out"), ServiceUnavailable("non_200"), guardian_status("armed")]
)
def test_a_failed_run_waits_for_the_guardian_final(tmp_path, first):
    control = FinishControl([first] * 4 + [guardian_status("stopped")])
    h = executing(Harness(tmp_path, control), FAILED)
    actions = passes(h, 5)
    assert names(actions).count("finish_deferred") == 1
    assert outcome(control)["guardian_final"]["status"] == "stopped"
    # The deferred pass imported and reported nothing.
    assert h.names().count("upload") == h.names().count("report_exited") == 1


def test_a_failed_run_records_without_a_final_once_the_bound_ran_out(tmp_path):
    control = FinishControl([TimeoutError("timed out")])
    h = executing(Harness(tmp_path, control), FAILED)
    actions = passes(h, module.FINISH_MAX_DEFERRALS + 5)
    assert names(actions).count("finish_deferred") == module.FINISH_MAX_DEFERRALS
    assert ("finish_retries_exhausted", "guardian_final") in [
        (a["action"], a["detail"]) for a in actions
    ]
    assert outcome(control)["guardian_final"] is None


def test_an_exhausted_finish_is_never_deferred_again(tmp_path, monkeypatch):
    """The group-stop hold and the final share one bound: neither restarts the other's."""
    monkeypatch.setattr(module, "FINISH_MAX_DEFERRALS", 2)
    control = GroupStopControl([dict(provider_id="group-1", status="armed")])
    control.finals = [TimeoutError("timed out")]
    h = executing(
        Harness(tmp_path, control),
        dict(FAILED, reason="stop_unresolved", stop_confirmed=False, provider_stop_confirmed=False),
    )
    h.executor._group_stop_next = _Never()
    actions = passes(h, 6)
    assert names(actions).count("finish_deferred") == 2
    assert names(actions).count("finish_retries_exhausted") == 1
    assert outcome(control)["guardian_final"] is None
    assert h.executor._finish_exhausted == set()


def test_a_reconciled_final_is_terminal(tmp_path):
    control = FinishControl([guardian_status("reconciled")])
    h = executing(Harness(tmp_path, control), FAILED)
    assert "finish_deferred" not in names(passes(h, 1))
    assert outcome(control)["guardian_final"]["status"] == "reconciled"
    assert h.names().count("guardian_final") == 1


def test_a_route_that_never_reached_the_provider_does_not_wait_for_a_stop(tmp_path):
    control = FinishControl([guardian_status("armed")])
    control.state = route_state(provider_id=None, termination_confirmed=False, receipts=[])
    h = executing(Harness(tmp_path, control), dict(FAILED, stop_confirmed=False))
    assert "finish_deferred" not in names(passes(h, 1))
    assert h.names().count("record_outcome") == 1


# --- P1-5: a guardian-side refusal is retried, and a passed run is bounded by time alone -------


@pytest.mark.parametrize("detail", sorted(module.FINISH_RETRY_DETAILS))
def test_a_passed_run_retries_a_guardian_refusal_of_its_import_and_final(tmp_path, detail):
    control = FinishControl(
        [ServiceUnavailable(detail)] * 4 + [guardian_status("stopped")],
        upload_errors=[ServiceUnavailable(detail)],
    )
    h = executing(Harness(tmp_path, control), RECEIPT)
    actions = passes(h, 5)
    assert "finish_deferred" in names(actions)
    recorded = outcome(control)
    assert recorded["manifest_id"] == "manifest_1"
    assert recorded["guardian_final"]["status"] == "stopped"


@pytest.mark.parametrize("detail", ["identity_mismatch", "oversize"])
def test_a_definite_guardian_failure_is_still_recorded_at_once(tmp_path, detail):
    assert module._finish_transient(ServiceUnavailable(detail)) is False


def test_a_six_minute_outage_at_a_two_second_poll_does_not_lose_a_passed_run(tmp_path):
    control = FinishControl([TimeoutError("timed out")])
    h = executing(Harness(tmp_path, control), RECEIPT)
    actions = passes(h, 180, seconds=2)
    assert set(names(actions)) & {"finish_retries_exhausted", "outcome_recorded"} == set()
    control.finals = [guardian_status("stopped")]
    passes(h, 1)
    assert outcome(control)["guardian_final"]["status"] == "stopped"


def test_a_passed_run_still_gives_up_after_the_time_bound(tmp_path):
    control = FinishControl([TimeoutError("timed out")])
    h = executing(Harness(tmp_path, control), RECEIPT)
    actions = passes(h, 40, seconds=60)
    assert "finish_retries_exhausted" in names(actions)
    assert outcome(control)["manifest_id"] == "manifest_1"


# --- P1-6: upload, then exit report -----------------------------------------------------------


def test_the_exit_is_not_reported_before_a_deferred_import_succeeds(tmp_path):
    control = FinishControl(
        [guardian_status("stopped")], upload_errors=[TimeoutError("t"), TimeoutError("t")]
    )
    h = executing(Harness(tmp_path, control), RECEIPT)
    actions = passes(h, 2)
    assert [a["detail"] for a in actions if a["action"] == "finish_deferred"] == [
        "import,exit_report"
    ] * 2
    assert "report_exited" not in h.names()
    passes(h, 2)
    order = [n for n in h.names() if n in {"upload", "report_exited", "record_outcome"}]
    assert order == ["upload", "report_exited", "record_outcome"]


def test_an_import_that_never_succeeds_still_reports_the_exit_before_the_outcome(tmp_path):
    control = FinishControl([guardian_status("stopped")], upload_errors=[TimeoutError("t")] * 99)
    h = executing(Harness(tmp_path, control), RECEIPT)
    passes(h, 40, seconds=60)
    order = [n for n in h.names() if n in {"report_exited", "record_outcome"}]
    assert order == ["report_exited", "record_outcome"]
    assert outcome(control)["manifest_id"] is None


# --- P1-7: the exit time is the provider's first confirmed stop --------------------------------


def _at(second):
    return f"2026-12-01T00:{second // 60:02d}:{second % 60:02d}Z"


def _route(*reads, stop=100, **over):
    """A stop effect at ``stop``, then one observe per ``(second, state, confirmed, extra)``."""
    effects = [dict(id="s", action="stop", requested_at=_at(stop))] if stop is not None else []
    receipts = []
    for index, (second, state, confirmed, extra) in enumerate(reads):
        effects.append(dict(id=f"o{index}", action="observe", requested_at=_at(second)))
        receipts.append(
            dict(
                effect_id=f"o{index}",
                provenance="provider",
                provider_id="group-1",
                state=state,
                termination_confirmed=confirmed,
                observed_at=_at(second),
                **extra,
            )
        )
    return route_state(effects=effects, receipts=receipts, **over)


@pytest.mark.parametrize(
    "reads,expected",
    [
        ([(110, "stopped", True, {}), (400, "stopped", True, {})], 110),
        # An unchanged run is folded into one receipt whose observed_at is the last poll.
        ([(400, "stopped", True, {"first_observed_at": _at(112), "polls": 9})], 112),
        ([(110, "stopping", False, {}), (120, "stopped", True, {})], 120),
        ([(110, "stopped", False, {}), (120, "stopped", True, {})], 120),
        # A failed read says nothing; a live group starts the stop again.
        (
            [(110, "stopped", True, {}), (120, "unknown", False, {}), (130, "stopped", True, {})],
            110,
        ),
        (
            [(110, "stopped", True, {}), (120, "running", False, {}), (130, "stopped", True, {})],
            130,
        ),
        # The settled read of the fresh group, before the start, is not the exit.
        ([(50, "stopped", True, {}), (120, "stopped", True, {})], 120),
        ([(120, "stopped", True, {"first_observed_at": _at(50)})], None),
    ],
)
def test_first_confirmed_stop(reads, expected):
    assert first_confirmed_stop(_route(*reads)) == (None if expected is None else _at(expected))


def test_first_confirmed_stop_needs_a_stop_effect_and_the_exact_group():
    read = (110, "stopped", True, {})
    assert first_confirmed_stop(_route(read, stop=None)) is None
    assert first_confirmed_stop(_route(read, provider_id="other")) is None
    assert first_confirmed_stop(_route(read, provider_id=None)) is None
    assert first_confirmed_stop(None) is None


def test_the_reported_exit_is_the_first_confirmed_stop(tmp_path):
    control = FinishControl([guardian_status("stopped")])
    control.state = _route((110, "stopped", True, {}), (700, "stopped", True, {}))
    h = executing(Harness(tmp_path, control), RECEIPT)
    passes(h, 1)
    (report,) = [c for c in control.calls if c[0] == "report_exited"]
    assert report[-1] == _at(110)


# --- P1-8 (executor half): a failed run's exit report is retried -------------------------------


def test_a_failed_runs_exit_report_is_retried_without_importing_twice(tmp_path):
    control = FinishControl(
        [guardian_status("stopped")], exit_errors=[sqlite3.OperationalError("database is locked")]
    )
    h = executing(Harness(tmp_path, control), FAILED)
    actions = passes(h, 4)
    assert [a["detail"] for a in actions if a["action"] == "finish_deferred"] == ["exit_report"]
    order = [
        n
        for n in h.names()
        if n in {"upload", "report_exited_failed", "report_exited", "record_outcome"}
    ]
    assert order == ["upload", "report_exited_failed", "report_exited", "record_outcome"]


def test_a_refused_exit_report_is_not_retried(tmp_path):
    control = FinishControl([guardian_status("stopped")], exit_errors=[Conflict("refused")])
    h = executing(Harness(tmp_path, control), FAILED)
    assert "finish_deferred" not in names(passes(h, 1))
    assert h.names().count("record_outcome") == 1


# --- P1-10: a cancelled running route with an unconfirmed stop is held --------------------------


def _cancelled(**over):
    return dict(
        FAILED,
        reason=RUNNING_CANCEL_PREFIX + "control_cancel_requested",
        stop_confirmed=False,
        provider_stop_confirmed=False,
        **over,
    )


def test_a_running_cancel_with_an_unconfirmed_stop_waits_for_the_guardian(tmp_path):
    control = GroupStopControl(
        [
            dict(provider_id="group-1", status="armed"),
            dict(provider_id="group-1", status="stopped"),
        ]
    )
    h = executing(Harness(tmp_path, control), _cancelled())
    h.executor._group_stop_next = _Never()
    actions = passes(h, 4)
    assert "finish_deferred" in names(actions)
    assert names(actions).index("group_stop_reported") < names(actions).index("outcome_recorded")


def test_a_running_cancel_with_a_confirmed_stop_is_not_held(tmp_path):
    control = GroupStopControl([dict(provider_id="group-1", status="armed")])
    h = executing(Harness(tmp_path, control), dict(_cancelled(), provider_stop_confirmed=True))
    assert "finish_deferred" not in names(passes(h, 1))
    assert h.names().count("record_outcome") == 1
