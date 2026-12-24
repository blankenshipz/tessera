"""The call lifecycle and idempotency bridge (MCP connector hub §4.2)."""

from __future__ import annotations

import itertools

import pytest

from tessera_control import mcp_idempotency as idem
from tessera_control.mcp_idempotency import (
    LEGAL_TRANSITIONS,
    OWNER_EVENTS,
    TERMINAL_STATES,
    UNCERTAIN_STATES,
    CallAction,
    CallEvent,
    CallState,
    IdempotencyMode,
    transition,
)

OWNER = {"actor_kind": "human", "actor_is_owner": True}
GARBAGE = (None, "", "NATIVE", "native ", "sent!", 0, True, [], {}, object())
MODES = tuple(IdempotencyMode)
UNCERTAIN = "tool_call_uncertain"
NEEDS_OWNER = "outcome_unknown_needs_owner"


def walk(mode, *events, state="new"):
    """Apply events in order; the last transition."""
    step = None
    for event in events:
        step = transition(mode, state, event, **OWNER)
        assert step.action is not CallAction.HOLD, (state, event, step)
        state = step.state
    return step


SENT = ("preview_passed", "intent_inserted", "send_started")
LOST = (*SENT, "send_uncertain")

# Every legal step that does not depend on the mode: state, event, next state, action, code.
COMMON = [
    ("new", "preview_passed", "previewed", "record_intent", None),
    ("new", "preview_needs_approval", "awaiting_approval", "request_approval", "approval_required"),
    ("new", "preview_refused", "refused", "record_outcome", None),
    ("awaiting_approval", "approval_granted", "approved", "record_intent", None),
    ("awaiting_approval", "approval_denied", "refused", "record_outcome", "approval_denied"),
    ("awaiting_approval", "approval_expired", "refused", "record_outcome", "approval_expired"),
    ("approved", "approval_expired", "refused", "record_outcome", "approval_expired"),
    ("approved", "recheck_refused", "refused", "record_outcome", None),
    ("approved", "intent_inserted", "intent_recorded", "send", None),
    ("previewed", "recheck_refused", "refused", "record_outcome", None),
    ("previewed", "intent_inserted", "intent_recorded", "send", None),
    ("intent_recorded", "recheck_refused", "refused", "record_outcome", None),
    ("intent_recorded", "send_started", "sent", "await_outcome", None),
    ("sent", "result_succeeded", "succeeded", "record_outcome", None),
    ("sent", "result_failed", "failed_definite", "record_outcome", None),
    ("outcome_unknown", "recovery_abandoned", "parked", "park_for_owner", NEEDS_OWNER),
    ("resend_allowed", "send_started", "resent", "await_outcome", None),
    ("resend_allowed", "recheck_refused", "parked", "park_for_owner", NEEDS_OWNER),
    ("resend_allowed", "recovery_abandoned", "parked", "park_for_owner", NEEDS_OWNER),
    ("resent", "result_succeeded", "succeeded", "record_outcome", None),
    ("parked", "owner_marked_done", "succeeded", "record_outcome", None),
    ("parked", "owner_marked_failed", "failed_definite", "record_outcome", None),
    ("parked", "owner_retry", "resend_allowed", "resend_same_key", None),
    ("succeeded", "replay", "succeeded", "return_recorded", "already_committed"),
    ("failed_definite", "replay", "failed_definite", "return_recorded", "already_committed"),
    ("refused", "replay", "refused", "return_recorded", None),
    ("intent_recorded", "replay", "intent_recorded", "report_uncertain", UNCERTAIN),
    ("sent", "replay", "sent", "report_uncertain", UNCERTAIN),
    ("outcome_unknown", "replay", "outcome_unknown", "report_uncertain", UNCERTAIN),
    ("resend_allowed", "replay", "resend_allowed", "report_uncertain", UNCERTAIN),
    ("resent", "replay", "resent", "report_uncertain", UNCERTAIN),
    ("parked", "replay", "parked", "report_uncertain", NEEDS_OWNER),
    *(
        (state, "replay_mismatch", state, "hold", "idempotency_key_reused")
        for state in (
            *("intent_recorded", "sent", "outcome_unknown", "resend_allowed", "resent"),
            *("parked", "succeeded", "failed_definite", "refused"),
        )
    ),
]
AFTER_LOSS = {
    "native": ("outcome_unknown", "resend_same_key", UNCERTAIN),
    "marker_reconcile": ("outcome_unknown", "run_probe", UNCERTAIN),
    "none": ("parked", "park_for_owner", NEEDS_OWNER),
}
BY_MODE = {
    "native": [
        ("outcome_unknown", "send_started", "resent", "await_outcome", None),
        ("outcome_unknown", "recheck_refused", "parked", "park_for_owner", NEEDS_OWNER),
    ],
    "marker_reconcile": [
        ("outcome_unknown", "probe_found", "succeeded", "record_outcome", None),
        ("outcome_unknown", "probe_absent", "resend_allowed", "resend_same_key", None),
        ("outcome_unknown", "probe_inconclusive", "parked", "park_for_owner", NEEDS_OWNER),
    ],
    "none": [],
}


def expected(mode):
    rows = {(state, event): rest for state, event, *rest in COMMON + BY_MODE[mode]}
    for state, event in (
        ("intent_recorded", "send_uncertain"),
        ("sent", "send_uncertain"),
        ("resend_allowed", "send_uncertain"),
        ("resent", "send_uncertain"),
        ("resent", "result_failed"),
    ):
        rows[state, event] = list(AFTER_LOSS[mode])
    return rows


@pytest.mark.parametrize("mode", MODES)
def test_every_state_and_event(mode):
    table = expected(mode)
    for state, event in itertools.product(CallState, CallEvent):
        step = transition(mode, state, event, **OWNER)
        if (state, event) in table:
            assert [step.state, step.action, step.code] == table[state, event], (state, event)
        else:
            assert step.state is state
            assert (step.action, step.code) == (CallAction.HOLD, "invalid_transition")
    listed = {(state, event) for found, state, event in LEGAL_TRANSITIONS if found is mode}
    assert listed == set(table)


def test_unknown_input_never_sends_and_changes_nothing():
    for mode, state, event in itertools.product(MODES, CallState, GARBAGE):
        step = transition(mode, state, event, **OWNER)
        assert (step.state, step.action, step.code) == (state, "hold", "invalid_record")
        step = transition(mode, event, "replay", **OWNER)
        assert (step.state, step.action, step.code) == (None, "hold", "invalid_record")
        assert step.model_code == UNCERTAIN


def test_an_unknown_mode_never_sends_but_a_sent_call_can_still_be_settled():
    for mode, state, event in itertools.product(GARBAGE, CallState, CallEvent):
        step = transition(mode, state, event, **OWNER)
        assert not step.may_send
        assert step.state not in {CallState.RESEND_ALLOWED, CallState.RESENT} - {state}
        if state not in UNCERTAIN_STATES:
            assert (step.state, step.action, step.code) == (state, "hold", "invalid_record")
    assert transition("bogus", "sent", "send_uncertain").state is CallState.PARKED
    assert transition("bogus", "sent", "result_succeeded").state is CallState.SUCCEEDED
    assert transition("bogus", "intent_recorded", "send_started").code == "invalid_record"
    assert transition("bogus", "parked", "owner_retry", **OWNER).code == "invalid_record"


@pytest.mark.parametrize("mode", MODES)
def test_replay_never_sends(mode):
    for state in CallState:
        for event in ("replay", "replay_mismatch"):
            step = transition(mode, state, event, **OWNER)
            assert step.state is state
            assert not step.may_send
    assert walk(mode, *SENT, "result_succeeded", "replay").code == "already_committed"


@pytest.mark.parametrize("mode", MODES)
def test_only_an_intent_or_a_settled_doubt_leads_to_a_send(mode):
    for (found, state, _event), step in LEGAL_TRANSITIONS.items():
        if found is mode and step.action is CallAction.SEND:
            assert state in {CallState.PREVIEWED, CallState.APPROVED}
            assert step.state is CallState.INTENT_RECORDED
    for state in TERMINAL_STATES:
        for event in CallEvent:
            assert transition(mode, state, event, **OWNER).state is state


def test_none_sends_again_only_when_the_owner_says_so():
    lost = walk("none", *LOST)
    assert (lost.state, lost.code) == ("parked", NEEDS_OWNER)
    resends = {
        (state, event)
        for (mode, state, event), step in LEGAL_TRANSITIONS.items()
        if mode is IdempotencyMode.NONE and step.action is CallAction.RESEND_SAME_KEY
    }
    assert resends == {("parked", "owner_retry")}
    # Without owner events, nothing reachable from a lost send sends again.
    seen, queue = set(), [CallState.PARKED, CallState.OUTCOME_UNKNOWN]
    while queue:
        state = queue.pop()
        seen.add(state)
        for event in set(CallEvent) - OWNER_EVENTS:
            step = transition("none", state, event, **OWNER)
            assert not step.may_send
            queue += {step.state} - seen
    assert seen == {CallState.PARKED, CallState.OUTCOME_UNKNOWN}


def test_native_sends_again_under_the_same_key():
    assert walk("native", *LOST).action is CallAction.RESEND_SAME_KEY
    assert walk("native", *LOST, "send_started", "result_succeeded").state is CallState.SUCCEEDED


def test_marker_reconcile_probes_first():
    assert walk("marker_reconcile", *LOST).action is CallAction.RUN_PROBE
    assert transition("marker_reconcile", "outcome_unknown", "send_started").code == (
        "invalid_transition"
    )
    assert walk("marker_reconcile", *LOST, "probe_found").state is CallState.SUCCEEDED
    assert walk("marker_reconcile", *LOST, "probe_absent").may_send
    assert walk("marker_reconcile", *LOST, "probe_inconclusive").state is CallState.PARKED


@pytest.mark.parametrize("mode", MODES)
def test_a_failed_second_send_does_not_settle_the_first(mode):
    assert transition(mode, "sent", "result_failed").state is CallState.FAILED_DEFINITE
    assert transition(mode, "resent", "result_failed").state in UNCERTAIN_STATES


@pytest.mark.parametrize("event", sorted(OWNER_EVENTS))
def test_only_a_human_owner_settles_a_parked_call(event):
    for actor_kind, is_owner, code in (
        ("agent", True, "human_required"),
        (None, True, "human_required"),
        ("human", False, "owner_only"),
        ("human", None, "owner_only"),
        ("human", "yes", "owner_only"),
    ):
        step = transition("none", "parked", event, actor_kind=actor_kind, actor_is_owner=is_owner)
        assert (step.state, step.action, step.code) == ("parked", "hold", code)
    assert transition("none", "parked", event, **OWNER).state is not CallState.PARKED


def test_the_model_hears_uncertain_until_the_outcome_is_known():
    for key, step in LEGAL_TRANSITIONS.items():
        assert (step.model_code == UNCERTAIN) == (step.state in UNCERTAIN_STATES), key
    assert walk("none", *LOST).model_code == UNCERTAIN
    assert walk("none", *SENT, "result_succeeded").model_code is None


def test_custom_connectors_default_to_none():
    assert idem.recorded_mode("custom", None) is IdempotencyMode.NONE
    assert idem.recorded_mode("custom", "native") is IdempotencyMode.NATIVE
    assert idem.recorded_mode("catalog", "marker_reconcile") is IdempotencyMode.MARKER_RECONCILE
    for kind, value in (("catalog", None), ("custom", "bogus"), ("bogus", "native"), (None, None)):
        assert idem.recorded_mode(kind, value) is None


def test_marker_is_stable_per_call_and_does_not_show_the_key():
    marker = idem.reconcile_marker("project-1", "key-1")
    assert marker == idem.reconcile_marker("project-1", "key-1")
    assert marker not in {
        idem.reconcile_marker("project-2", "key-1"),
        idem.reconcile_marker("project-1", "key-2"),
    }
    assert "key-1" not in marker
    for project, key in ((None, "k"), ("", "k"), ("a\0b", "k"), ("p", ""), ("p", None)):
        with pytest.raises(ValueError):
            idem.reconcile_marker(project, key)
