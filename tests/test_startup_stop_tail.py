"""The stop tail is bounded for every stop cause once the guardian stopped the exact group
(ADR 0270, widening ADR 0266 item 3), and an outcome left at that bound is held for the
guardian's confirmed stop (ADR 0266 item 5, widened).

Fakes only: the live-check driver on a fake clock (``ExitedSession`` from the ADR 0266 tests,
with the guardian's recorded stop cause swapped) and the executor's hold predicate."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_salad_route_ended_promptly import WINDOW, ExitedSession, drive

from tessera_control.campaign_salad_executor import SaladCampaignExecutor
from tessera_control.salad_exit_watch import NONZERO_EXIT_CAUSE
from tessera_control.salad_live_check import STOP_CONFIRM_SECONDS

SETTLE_BOUND = 300  # "settles in under 5 minutes" after the guardian stopped the group


class StoppedFor(ExitedSession):
    """The guardian stops and seals the exact group for ``cause`` (refusing the next beat with
    ``stop_only``); control's own observe never confirms termination, as in the incidents."""

    def __init__(self, cause, *, guardian_stops=True, custody=True):
        super().__init__(refuse_beat=True, control_confirms=False, guardian_stops=guardian_stops)
        self.cause = cause
        self.proof["custody_work_begun"] = custody

    def evidence(self, route):
        proof = super().evidence(route)
        if self._exited() and self.cause != NONZERO_EXIT_CAUSE:
            proof["stop_cause"] = self.cause
            proof.pop("start_events", None)
        return proof


CAUSES = [
    NONZERO_EXIT_CAUSE,
    "allocation_changed",  # custody had begun (the default here): not a pre-custody move
    "deadline",
    "heartbeat_silence",
    "exposure_fenced",
    "workload_failed:oom",
]


@pytest.mark.parametrize("cause", CAUSES)
def test_each_stop_cause_settles_within_five_minutes_of_the_guardians_stop(cause):
    session = StoppedFor(cause)
    receipt = drive(session)
    sealed = session.started_at + session.sealed_at
    assert session.now - sealed <= SETTLE_BOUND, (cause, session.now - sealed)
    assert session.now < WINDOW / 2
    # Nothing was confirmed or accepted on the guardian's word alone.
    assert receipt["status"] == "inconclusive"
    assert receipt["stop_confirmed"] is False
    assert receipt["provider_stop_confirmed"] is False
    assert receipt["stop_tail_bounded"] is True
    # One exact cancel and one exact stop; nothing restarted or deleted.
    assert session.actions.count("stop") == 1 and "delete" not in session.actions
    assert session.actions.count("start") == 1


@pytest.mark.parametrize("cause", ["deadline", "allocation_changed"])
def test_without_the_guardians_own_stop_the_tail_keeps_the_route_window(cause):
    session = StoppedFor(cause, guardian_stops=False)
    receipt = drive(session)
    assert session.now >= WINDOW, session.now
    assert "stop_tail_bounded" not in receipt
    assert receipt["stop_confirmed"] is False


@pytest.mark.parametrize("cause", ["allocation_changed", "deadline"])
def test_before_custody_the_tail_keeps_the_route_window_wait(cause):
    """ADR 0257: a reallocation before custody (or any stop before it) keeps waiting for the
    provider's confirmation up to the route window, so a slow confirmation is still classed as
    a pre-custody reallocation and never left early as inconclusive."""
    session = StoppedFor(cause, custody=False)
    receipt = drive(session)
    assert session.now >= WINDOW, session.now
    assert "stop_tail_bounded" not in receipt
    assert receipt["custody_work_begun"] is False


def test_the_shorter_bound_is_the_existing_stop_confirm_window():
    assert STOP_CONFIRM_SECONDS == 120 < SETTLE_BOUND


# -- the executor holds the outcome of a bounded tail ----------------------------------------


def _held(receipt, state=None):
    executor = SaladCampaignExecutor.__new__(SaladCampaignExecutor)
    reported = []
    executor._report_group_stop = lambda item: reported.append(item["attempt_id"])
    executor._group_stop_given_up = set()
    executor._route_dir = lambda route_id: Path("/nonexistent-route-dir")
    executor._defer_finish = lambda attempt, steps: True
    executor._note = lambda *a: None
    import tessera_control.campaign_salad_executor as module

    original = module._read_private_json
    module._read_private_json = lambda path: None
    try:
        state = state or {
            "effects": [{"action": "create"}],
            "provider_id": "group-1",
            "termination_confirmed": False,
        }
        held = executor._unconfirmed_stop_held(
            {"attempt_id": "att", "route_id": "r"}, receipt, state
        )
    finally:
        module._read_private_json = original
    return held, reported


def test_a_bounded_tail_is_held_for_the_guardians_confirmed_stop_whatever_its_reason():
    receipt = {"reason": "deadline_reached", "stop_tail_bounded": True, "stop_confirmed": False}
    held, reported = _held(receipt)
    assert held is True and reported == ["att"]


def test_without_the_marker_an_unlisted_reason_is_not_held_as_before():
    held, reported = _held({"reason": "deadline_reached", "stop_confirmed": False})
    assert held is False and reported == []


def test_a_confirmed_stop_is_never_held_even_with_the_marker():
    receipt = {"reason": "x", "stop_tail_bounded": True, "stop_confirmed": True}
    assert _held(receipt)[0] is False
