"""ADR 0334: a sent create with no recorded group is confirmed stopped by the reserved name.

The f-02 field run: a create was sent, control's bind never completed (the route has no
``provider_id``), the child's own stop failed its preflight read, and the executor held on
``group_stop_held`` / ``group_identity_unrecorded`` until 30 deferrals ran out, although a later
``salad-group-state`` read by the reservation's group name showed the group stopped with no
instances. The executor now asks the guardian's read-only ``group_state`` for the reservation's
group and ends the hold only on an affirmative reading (stopped with a complete zero count, or
proven absent); a deterministic refusal ends it at once with a closed reason, never as a
confirmation. Fakes and fake clocks only: no network, no provider, no live database.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from test_campaign_salad_executor import Harness, item
from test_salad_exited_nonzero_group_stop_hold import IncidentControl, _incident_receipt, _Never
from test_salad_exited_nonzero_group_stop_hold import _run as run_finish

from tessera_control.campaign_salad_executor import (
    FINISH_MAX_DEFERRALS,
    GROUP_STOP_BY_NAME_MARKER,
    GROUP_STOP_BY_NAME_RECEIPT_KEY,
    GROUP_STOP_MARKER,
    StoreControl,
    group_name_stop_hold_reason,
)
from tessera_control.salad_server import GuardianRefused, GuardianUnavailable

GROUP = "group-1"
RESERVATION = "r" * 64


def reply(**over):
    value = dict(
        reservation=RESERVATION,
        outcome="stopped",
        identity_used="group_name",
        identity_recorded=False,
        provider_id=None,
        group_name="tessera-route-1",
        instance_count=0,
        instance_counts_complete=True,
        provider_status="stopped",
        read_at=100.0,
        provider_reads=2,
        detail="group_identity_unrecorded",
        group_label=None,
    )
    value.update(over)
    return value


STOPPED = reply()
ABSENT = reply(
    outcome="absent",
    provider_status=None,
    instance_count=0,
    instance_counts_complete=None,
    detail="name_404_list_complete",
)


class NameControl(IncidentControl):
    """A sent create whose bind never completed: no group on the route. The guardian's
    ``group_state`` answers (or raises) from a script; its status (``guardian_stop``) is never
    the evidence here."""

    def __init__(self, answers, *, provider_id=None, effects=None):
        super().__init__([dict(provider_id=GROUP, status="stopped", reason="x")])
        self.answers = list(answers)
        self.state = dict(
            self.state,
            provider_id=provider_id,
            effects=effects if effects is not None else [{"id": "e1", "action": "create"}],
        )

    def guardian_group_state(self, route_id):
        self._c("guardian_group_state", route_id)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _harness(tmp_path, control):
    h = Harness(tmp_path, control)
    h.executor._group_stop_next = _Never()
    return h


def _pairs(actions):
    return [(a["action"], a["detail"]) for a in actions]


def _outcome(control):
    return next(c for c in control.calls if c[0] == "record_outcome")[2]


def _marker(tmp_path):
    path = tmp_path / "work" / "route_1" / GROUP_STOP_BY_NAME_MARKER
    return json.loads(path.read_text()) if path.exists() else None


@pytest.mark.parametrize("answer", [STOPPED, ABSENT], ids=["stopped_zero", "absent_proven"])
def test_a_reserved_name_read_terminal_confirms_and_records_at_once(tmp_path, answer):
    control = NameControl([answer])
    h = _harness(tmp_path, control)
    actions = run_finish(h, _incident_receipt(), passes=2)
    assert ("group_stop_confirmed_by_name", answer["outcome"]) in _pairs(actions)
    assert ("group_stop_held", "group_identity_unrecorded") not in _pairs(actions)
    names = [a["action"] for a in actions]
    assert "finish_retries_exhausted" not in names and "finish_deferred" not in names
    assert h.names().count("record_outcome") == 1
    # Never control termination evidence: control accepts a group stop only for its own group.
    assert "report_group_stopped" not in h.names() and "guardian_stop" not in h.names()
    marker = _marker(tmp_path)
    assert marker["confirmed"] is True and marker["outcome"] == answer["outcome"]
    assert marker["instance_count"] == 0
    assert not (tmp_path / "work" / "route_1" / GROUP_STOP_MARKER).exists()
    carried = _outcome(control)["live_receipt"][GROUP_STOP_BY_NAME_RECEIPT_KEY]
    assert carried == marker
    # Read once; a later pass reads nothing more.
    assert h.names().count("guardian_group_state") == 1


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (reply(outcome="exists", provider_status="running", instance_count=1), "not_stopped"),
        (reply(outcome="exists", provider_status="deploying", instance_count=0), "not_stopped"),
        (reply(outcome="exists", provider_status=None, instance_count=None), "not_stopped"),
        (reply(outcome="exists", provider_status="failed", instance_count=0), "not_stopped"),
        (reply(instance_count=2), "instances_present"),
        (reply(instance_counts_complete=False), "counts_incomplete"),
        (reply(outcome="unreadable", provider_status=None, instance_count=None), "unreadable"),
        (reply(outcome="absent", detail="list_partial", provider_status=None), "unreadable"),
    ],
)
def test_anything_but_an_affirmative_reading_holds(tmp_path, answer, reason):
    control = NameControl([answer])
    h = _harness(tmp_path, control)
    actions = run_finish(h, _incident_receipt(), passes=3)
    assert ("group_stop_held", "reserved_name_" + reason) in _pairs(actions)
    assert "group_stop_confirmed_by_name" not in [a["action"] for a in actions]
    assert "record_outcome" not in h.names() and "report_group_stopped" not in h.names()
    assert [a["action"] for a in actions].count("finish_deferred") == 3
    assert _marker(tmp_path) is None


@pytest.mark.parametrize(
    "error",
    [GuardianUnavailable(), GuardianRefused("group_state_rate_limited"), ValueError("malformed")],
)
def test_a_failed_name_read_never_confirms(tmp_path, error):
    control = NameControl([error])
    h = _harness(tmp_path, control)
    actions = run_finish(h, _incident_receipt(), passes=2)
    held = [d for a, d in _pairs(actions) if a == "group_stop_held"]
    assert held and all(d.startswith("reserved_name_") for d in held)
    assert "record_outcome" not in h.names()
    assert _marker(tmp_path) is None


def test_a_running_group_that_later_reads_stopped_then_confirms(tmp_path):
    running = reply(outcome="exists", provider_status="running", instance_count=1)
    control = NameControl([GuardianUnavailable(), running, STOPPED])
    h = _harness(tmp_path, control)
    actions = run_finish(h, _incident_receipt(), passes=5)
    names = [a["action"] for a in actions]
    assert names.count("finish_deferred") == 2
    assert names.index("group_stop_confirmed_by_name") < names.index("outcome_recorded")
    assert h.names().count("record_outcome") == 1


def test_a_group_that_never_reads_terminal_still_ends_at_the_bound_unconfirmed(tmp_path):
    running = reply(outcome="exists", provider_status="running", instance_count=1)
    control = NameControl([running])
    h = _harness(tmp_path, control)
    actions = run_finish(h, _incident_receipt(), passes=FINISH_MAX_DEFERRALS + 2)
    assert ("finish_retries_exhausted", "group_stop") in _pairs(actions)
    assert h.names().count("record_outcome") == 1
    # Nothing is claimed: no marker, no annotation, no confirmation.
    assert GROUP_STOP_BY_NAME_RECEIPT_KEY not in _outcome(control)["live_receipt"]
    assert _marker(tmp_path) is None


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        (GuardianRefused("reservation_missing"), "reservation_missing"),
        (GuardianRefused("invalid_admin_request"), "invalid_admin_request"),
        (None, "guardian_unconfigured"),
    ],
)
def test_a_deterministic_refusal_resolves_at_once_with_a_closed_reason(tmp_path, answer, code):
    control = NameControl([answer])
    h = _harness(tmp_path, control)
    actions = run_finish(h, _incident_receipt(), passes=2)
    assert ("group_stop_unresolvable", code) in _pairs(actions)
    names = [a["action"] for a in actions]
    assert "finish_deferred" not in names and "group_stop_confirmed_by_name" not in names
    assert h.names().count("record_outcome") == 1
    marker = _marker(tmp_path)
    assert marker == {"confirmed": False, "unresolvable": code}
    assert _outcome(control)["live_receipt"][GROUP_STOP_BY_NAME_RECEIPT_KEY] == marker
    assert h.names().count("guardian_group_state") == 1


def test_an_unresolvable_marker_is_kept_across_a_restart(tmp_path):
    control = NameControl([GuardianRefused("reservation_missing")])
    h = _harness(tmp_path, control)
    h.executor._group_stop_given_up = set()  # a restarted executor's memory
    route = tmp_path / "work" / "route_1"
    route.mkdir(parents=True, mode=0o700)
    (route / GROUP_STOP_BY_NAME_MARKER).write_text(
        json.dumps({"confirmed": False, "unresolvable": "reservation_missing"})
    )
    assert h.executor._group_stop_settled(item("executing")) is True
    h.executor._report_group_stop(item("executing"))
    assert "guardian_group_state" not in h.names()


def test_a_recorded_group_still_uses_the_guardians_exact_stop(tmp_path):
    control = NameControl([STOPPED], provider_id=GROUP)
    control.stops = [dict(provider_id=GROUP, status="stopped", reason="exact_terminal_and_sealed")]
    h = _harness(tmp_path, control)
    actions = run_finish(h, _incident_receipt(), passes=2)
    assert "guardian_group_state" not in h.names()
    assert control.termination_evidence == [("provider_group_stopped", GROUP)]
    assert ("group_stop_reported", "stopped") in _pairs(actions)
    assert GROUP_STOP_BY_NAME_RECEIPT_KEY not in _outcome(control)["live_receipt"]


def test_a_control_port_without_the_name_read_holds_as_before(tmp_path):
    control = NameControl([STOPPED])
    control.guardian_group_state = None
    h = _harness(tmp_path, control)
    actions = run_finish(h, _incident_receipt(), passes=2)
    assert ("group_stop_held", "group_identity_unrecorded") in _pairs(actions)
    assert "record_outcome" not in h.names()


def test_no_create_effect_is_still_not_held_and_never_read(tmp_path):
    control = NameControl([STOPPED], effects=[])
    h = _harness(tmp_path, control)
    actions = run_finish(h, _incident_receipt(), passes=1)
    assert "guardian_group_state" not in h.names() and "guardian_stop" not in h.names()
    assert "finish_deferred" not in [a["action"] for a in actions]
    assert h.names().count("record_outcome") == 1
    assert GROUP_STOP_BY_NAME_RECEIPT_KEY not in _outcome(control)["live_receipt"]


def test_the_reading_predicate():
    assert group_name_stop_hold_reason(STOPPED) is None
    assert group_name_stop_hold_reason(ABSENT) is None
    assert group_name_stop_hold_reason(None) == "reserved_name_unreadable"
    assert group_name_stop_hold_reason(reply(instance_count=True)) == "reserved_name_unreadable"
    assert group_name_stop_hold_reason(reply(provider_status="running")) == (
        "reserved_name_unreadable"
    )
    assert group_name_stop_hold_reason(reply(outcome="absent", instance_count=1)) == (
        "reserved_name_unreadable"
    )


def test_store_control_reads_the_routes_reservation_or_answers_none():
    control = object.__new__(StoreControl)
    control.worker = {"id": "w"}
    control.routes = SimpleNamespace(get=lambda worker, route_id: {"id": route_id})
    control.guardian_group_state_reader = None
    assert control.guardian_group_state("route_1") is None
    seen = []
    control.guardian_group_state_reader = lambda state: seen.append(state) or STOPPED
    assert control.guardian_group_state("route_1") is STOPPED
    assert seen == [{"id": "route_1"}]


@pytest.mark.parametrize(
    "kept",
    [
        {"confirmed": True, "outcome": "stopped", "instance_count": 0},
        {"confirmed": False, "unresolvable": "reservation_missing"},
    ],
    ids=["confirmed", "unresolvable"],
)
def test_a_group_recorded_after_the_name_reading_still_sends_the_exact_report(tmp_path, kept):
    """N6: the by-name marker shortens the hold only while the route has no group. Once control
    records the group, the guardian's exact-id stop is read and reported as evidence."""
    control = NameControl([STOPPED], provider_id=GROUP)
    control.stops = [dict(provider_id=GROUP, status="stopped", reason="exact_terminal_and_sealed")]
    h = _harness(tmp_path, control)
    route = tmp_path / "work" / "route_1"
    route.mkdir(parents=True, mode=0o700)
    (route / GROUP_STOP_BY_NAME_MARKER).write_text(json.dumps(kept))
    h.executor._report_group_stop(item("executing"))
    assert "guardian_group_state" not in h.names()
    assert control.termination_evidence == [("provider_group_stopped", GROUP)]
    assert json.loads((route / GROUP_STOP_MARKER).read_text())["reported"] is True


def test_an_unresolvable_reading_does_not_give_up_the_exact_report(tmp_path):
    control = NameControl([GuardianRefused("reservation_missing")])
    h = _harness(tmp_path, control)
    (tmp_path / "work" / "route_1").mkdir(parents=True, mode=0o700)
    h.executor._report_group_stop(item("executing"))
    assert _marker(tmp_path) == {"confirmed": False, "unresolvable": "reservation_missing"}
    assert "att_1" not in h.executor._group_stop_given_up
    assert h.executor._group_stop_settled(item("executing")) is True
    control.state = dict(control.state, provider_id=GROUP)
    control.stops = [dict(provider_id=GROUP, status="stopped", reason="exact_terminal_and_sealed")]
    h.executor._report_group_stop(item("executing"))
    assert control.termination_evidence == [("provider_group_stopped", GROUP)]
    assert h.names().count("guardian_group_state") == 1
