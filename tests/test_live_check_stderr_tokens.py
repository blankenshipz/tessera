"""ADR 0329: the journal names why a request was refused before the provider call and why a
stop tail is waiting, as closed tokens only.

The live check's stderr is never echoed. Its own fixed-shape lines are reduced to closed tokens
(vocabulary members only) and counted; the stop tail says why it waits once a minute.
"""

from __future__ import annotations

import logging

import pytest
from test_salad_live_check_fenced_stop import drive
from test_salad_live_check_precustody_tail import PrecustodySession

from tessera_control import salad_presend
from tessera_control.campaign_salad_executor import (
    LIVE_CHECK_STDERR_SLOW_WRITE,
    LIVE_CHECK_STDERR_UNCLASSIFIED,
    RouteExitedWithoutReceipt,
    live_check_result,
    live_check_stderr_class,
    live_check_stderr_tokens,
)
from tessera_control.salad_live_check import (
    HARD_STOP_CAUSES,
    STOP_TAIL_CAP_SECONDS,
    TAIL_WAIT_LOG_SECONDS,
    TAIL_WAIT_REASONS,
    _tail_wait_reason,
)

SECRET = "sk-" + "s" * 40
REFUSED = "salad request refused before the provider call: operation={} detail={} error_type={}"
OPERATIONS = ["create_stopped", "start", "stop", "delete", "read_group", "read_instance"]


def refused(operation, detail, error="Conflict"):
    return REFUSED.format(operation, detail, error).encode() + b"\n"


@pytest.mark.parametrize("detail", sorted(salad_presend.SERVER_PRESEND))
@pytest.mark.parametrize("operation", OPERATIONS)
def test_each_refusal_before_the_provider_call_classifies(operation, detail):
    assert len(salad_presend.SERVER_PRESEND) == 4
    token = f"refused_before_call.{operation}.{detail}"
    assert live_check_stderr_class(refused(operation, detail)) == token
    assert live_check_stderr_tokens(refused(operation, detail)) == {token: 1}


@pytest.mark.parametrize(
    "line",
    [
        refused("read_instance", "something_new"),  # a detail outside the vocabulary
        refused("read_events", "recheck_refused"),  # an operation a worker never sends
        refused("read_instance", "recheck_refused", error=SECRET),
        refused("read_instance", "recheck_refused")[:-1] + b" and more\n",  # trailing text
        (REFUSED.format("stop", "recheck_refused", "Conflict") + " " + SECRET + "\n").encode(),
        ("warning: " + SECRET + "\n").encode(),
        b"live check stop tail waiting: reason=made_up seconds=60\n",
        b"live check hard stop: cause=made_up\n",
    ],
)
def test_unknown_text_stays_unclassified_and_is_never_echoed(line):
    assert live_check_stderr_class(line) == LIVE_CHECK_STDERR_UNCLASSIFIED
    tokens = live_check_stderr_tokens(line)
    assert set(tokens) == {LIVE_CHECK_STDERR_UNCLASSIFIED}
    assert SECRET not in repr(tokens)


def test_an_exception_class_on_the_last_line_still_wins():
    stderr = refused("stop", "recheck_refused") + b"sqlite3.OperationalError: database is locked\n"
    assert live_check_stderr_class(stderr) == "OperationalError"
    assert live_check_stderr_tokens(stderr) == {
        "refused_before_call.stop.recheck_refused": 1,
        LIVE_CHECK_STDERR_UNCLASSIFIED: 1,
    }


def test_the_smoke_stderr_names_the_refused_read_among_the_slow_writes():
    stderr = (
        b"slow_write_transaction op=command_write held_ms=4468\n"
        b"slow_write_transaction op=command_write_held held_ms=4469\n"
        + refused("read_instance", "recheck_refused")
        + b"slow_write_transaction op=command_write held_ms=1604\n"
        b"live check stop tail waiting: reason=guardian_stop_unreported seconds=61\n"
        b"live check stop tail waiting: reason=guardian_stop_unreported seconds=122\n"
        b"slow_write_transaction op=command_write held_ms=257 rows=3\n"
    )
    assert live_check_stderr_class(stderr) == LIVE_CHECK_STDERR_SLOW_WRITE
    assert live_check_stderr_tokens(stderr) == {
        "slow_write_transaction": 4,
        "refused_before_call.read_instance.recheck_refused": 1,
        "stop_tail_waiting.guardian_stop_unreported": 2,
    }


@pytest.mark.parametrize("cause", sorted(HARD_STOP_CAUSES))
def test_a_hard_stop_line_classifies(cause):
    line = f"live check hard stop: cause={cause}\n".encode()
    assert live_check_stderr_class(line) == f"hard_stop.{cause}"


def test_the_executor_journal_gets_the_tokens_and_no_text(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="tessera_control.campaign_salad_executor")
    stderr = refused("create_stopped", "recheck_refused") + ("note " + SECRET + "\n").encode()
    with pytest.raises(RouteExitedWithoutReceipt):
        live_check_result(tmp_path, b"", stderr)
    lines = [record.getMessage() for record in caplog.records]
    assert "live check stderr: stderr_unclassified" in lines
    assert (
        "live check stderr tokens: refused_before_call.create_stopped.recheck_refused=1 "
        "stderr_unclassified=1"
    ) in lines
    assert SECRET not in caplog.text


def test_plain_unclassified_stderr_adds_no_token_line(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="tessera_control.campaign_salad_executor")
    with pytest.raises(RouteExitedWithoutReceipt):
        live_check_result(tmp_path, b"", b"something else\n")
    assert not [r for r in caplog.records if "stderr tokens" in r.getMessage()]


def test_the_stop_tail_says_why_it_waits_once_a_minute(caplog):
    caplog.set_level(logging.WARNING, logger="tessera_control.salad_live_check")
    # Fenced, the group reads stopped with unknown counts, the guardian silent: to the cap.
    session = PrecustodySession(begun=True, log=None, counts="unknown")
    receipt = drive(session)
    lines = [r.getMessage() for r in caplog.records if "stop tail waiting" in r.getMessage()]
    minutes = STOP_TAIL_CAP_SECONDS // TAIL_WAIT_LOG_SECONDS
    assert minutes - 1 <= len(lines) <= minutes
    # Every line is one the executor classifies: closed tokens only.
    for line in lines:
        token = live_check_stderr_class(line.encode() + b"\n")
        assert token == "stop_tail_waiting.provider_counts_unconfirmed", line
    assert receipt["stop_tail_wait"]["reason"] == "provider_counts_unconfirmed"
    assert receipt["stop_tail_wait"]["seconds"] >= STOP_TAIL_CAP_SECONDS - 2 * TAIL_WAIT_LOG_SECONDS


def test_a_tail_that_ends_within_a_minute_logs_nothing_and_adds_no_key(caplog):
    caplog.set_level(logging.WARNING, logger="tessera_control.salad_live_check")
    receipt = drive(PrecustodySession())
    assert "stop_tail_wait" not in receipt
    assert not [r for r in caplog.records if "stop tail waiting" in r.getMessage()]


def test_the_waiting_reason_is_always_a_closed_token():
    stopped = {"provider_status": "stopped", "termination_confirmed": True}
    refused_read = {
        "provider_status": "unknown",
        "effects": [{"id": "e1", "action": "observe"}],
        "receipts": [{"effect_id": "e1", "proxy_presend": "recheck_refused"}],
    }
    cases = [
        (stopped, {"guardian_group_stopped": True}, "control_stop_unconfirmed"),
        (stopped, {}, "guardian_stop_unreported"),
        (dict(stopped, termination_confirmed=False), {}, "provider_counts_unconfirmed"),
        (refused_read, {}, "read_refused_before_call"),
        ({"provider_status": "running"}, {}, "provider_not_stopped"),
        ({}, {}, "provider_not_stopped"),
    ]
    for state, evidence, expected in cases:
        assert _tail_wait_reason(state, evidence) == expected
        assert expected in TAIL_WAIT_REASONS
