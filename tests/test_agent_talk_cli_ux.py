"""The operator's view of ``tessera agent``: log paging, retries, hints and status text.

A scripted transport stands in for the control plane: no network, no store, no provider.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from tessera_control.agent_research_review import ReviewError
from tessera_control.agent_talk_cli import run
from tessera_control.agent_talk_render import (
    error_hint,
    list_text,
    log_line,
    sanitize_terminal_text,
    status_text,
)
from tessera_control.cli import parser

AGENT = "chem-researcher"
HEADER_PATH = "/private/owner-header-file"
SECRET = "synthetic-secret-token"
NOW = datetime(2026, 1, 2, 12, 0, 0, tzinfo=UTC)


def _cli(args, transport, sleep=None):
    """``tessera agent ARGS`` over ``transport(method, path, body, key)``: code, printed, sleeps."""
    arguments = parser().parse_args(
        ["agent", *args, "--owner-header", HEADER_PATH, "--project-id", "p1"]
    )
    printed: list[str] = []
    sleeps: list[float] = []
    code = run(
        arguments,
        transport_factory=lambda identity: transport,
        out=printed.append,
        sleep=sleep or sleeps.append,
    )
    return code, printed, sleeps


class Script:
    """Answers each call with the next step; an exception step is raised. The last repeats."""

    def __init__(self, *steps):
        self.steps = list(steps)
        self.paths: list[str] = []

    def __call__(self, method, path, body=None, key=None):
        self.paths.append(path)
        step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        if isinstance(step, BaseException):
            raise step
        return step


def _entry(n):
    return {"run_id": "run-1", "seq": n, "at": 0, "line": f"step {n}", "cursor": n}


def _page(first, last, head=None):
    entries = [_entry(n) for n in range(first, last + 1)]
    return 200, {"agent": AGENT, "entries": entries, "next_after": last if head is None else head}


def _backlog(total=450, size=200):
    """A log of ``total`` one-line reports, served as the control plane pages it."""

    def transport(method, path, body=None, key=None):
        after = int(path.split("after=")[1].split("&")[0])
        return _page(after + 1, min(after + size, total), head=min(after + size, total))

    return transport


def _steps(printed):
    return [int(line.rsplit(" ", 1)[1]) for line in printed]


class StopAfter:
    """A sleep that records its calls and presses Ctrl-C on the ``n``-th."""

    def __init__(self, n):
        self.n = n
        self.calls: list[float] = []

    def __call__(self, seconds):
        self.calls.append(seconds)
        if len(self.calls) >= self.n:
            raise KeyboardInterrupt


# -- log paging -------------------------------------------------------------------------------
def test_log_prints_every_page_of_the_backlog():
    code, printed, sleeps = _cli(["log", AGENT], _backlog())
    assert code == 0 and sleeps == []
    assert _steps(printed) == list(range(1, 451))


def test_log_continues_past_a_page_whose_entries_were_all_filtered_out():
    script = Script(_page(1, 0, head=200), _page(201, 202), _page(1, 0, head=202))
    code, printed, _ = _cli(["log", AGENT, "--run", "run-1"], script)
    assert code == 0 and _steps(printed) == [201, 202]
    assert all("run_id=run-1" in path for path in script.paths)


@pytest.mark.parametrize("head", [2, 1])  # repeats, and moves backwards
def test_log_stops_when_the_cursor_does_not_advance(head, capsys):
    script = Script(_page(1, 2), _page(3, 4, head=head))
    code, printed, _ = _cli(["log", AGENT], script)
    assert code == 0 and len(script.paths) == 2
    assert _steps(printed) == [1, 2, 3, 4]
    assert "did not advance" in capsys.readouterr().err


def test_follow_prints_a_stalled_page_once():
    stop = StopAfter(3)
    code, printed, _ = _cli(["log", AGENT, "--follow"], Script(_page(1, 2, head=0)), stop)
    assert code == 130 and _steps(printed) == [1, 2]


def test_follow_sleeps_only_once_caught_up():
    stop = StopAfter(1)
    seen_at_sleep = []
    printed: list[str] = []

    def sleep(seconds):
        seen_at_sleep.append(len(printed))
        stop(seconds)

    arguments = parser().parse_args(
        ["agent", "log", AGENT, "--follow", "--poll-seconds", "2",
         "--owner-header", HEADER_PATH, "--project-id", "p1"]
    )  # fmt: skip
    code = run(arguments, lambda identity: _backlog(), out=printed.append, sleep=sleep)
    assert code == 130
    assert seen_at_sleep == [450] and stop.calls == [2.0]


def test_follow_prints_what_arrives_later():
    script = Script(_page(1, 2), _page(1, 0, head=2), _page(3, 3), _page(1, 0, head=3))
    code, printed, _ = _cli(["log", AGENT, "--follow"], script, StopAfter(2))
    assert code == 130 and _steps(printed) == [1, 2, 3]


@pytest.mark.parametrize(("tail", "expected"), [("3", [448, 449, 450]), ("999", range(1, 451))])
def test_tail_prints_the_newest_entries_of_the_whole_log(tail, expected):
    code, printed, _ = _cli(["log", AGENT, "--tail", tail], _backlog())
    assert code == 0 and _steps(printed) == list(expected)


def test_tail_limits_the_backlog_but_not_followed_entries():
    script = Script(_page(1, 5), _page(1, 0, head=5), _page(6, 8), _page(1, 0, head=8))
    code, printed, _ = _cli(["log", AGENT, "--follow", "--tail", "1"], script, StopAfter(2))
    assert code == 130 and _steps(printed) == [5, 6, 7, 8]


def test_log_json_prints_one_object_per_entry():
    code, printed, _ = _cli(["log", AGENT, "--json", "--tail", "2"], _backlog(5))
    assert code == 0 and [json.loads(line)["seq"] for line in printed] == [4, 5]


@pytest.mark.parametrize(
    "option",
    ["--tail=0", "--tail=-1", "--poll-seconds=0", "--poll-seconds=-1", "--poll-seconds=nan",
     "--poll-seconds=inf"],
)  # fmt: skip
def test_invalid_log_options_are_refused_before_any_call(option, capsys):
    script = Script(_page(1, 1))
    code, printed, _ = _cli(["log", AGENT, option], script)
    assert code == 2 and printed == [] and script.paths == []
    assert option.split("=")[0] in json.loads(capsys.readouterr().err)["error"]


# -- follow: transient failures ---------------------------------------------------------------
TRANSIENT = [
    (502, None),
    (503, None),
    (504, None),
    ReviewError("slow", kind="timeout", retryable=True),
    ReviewError("refused", kind="refused"),
    ReviewError("reset", kind="unreachable"),
]


@pytest.mark.parametrize("failure", TRANSIENT, ids=str)
def test_follow_survives_five_consecutive_transient_failures(failure, capsys):
    script = Script(*[failure] * 5, _page(1, 1), _page(1, 0, head=1))
    code, printed, _ = _cli(["log", AGENT, "--follow"], script, StopAfter(6))
    assert code == 130 and _steps(printed) == [1]
    err = capsys.readouterr().err
    assert "retry 1/5" in err and "retry 5/5" in err


@pytest.mark.parametrize("failure", TRANSIENT, ids=str)
def test_follow_fails_on_the_sixth_consecutive_failure(failure, capsys):
    script = Script(failure)
    code, printed, sleeps = _cli(["log", AGENT, "--follow"], script)
    assert code == 1 and printed == []
    assert len(script.paths) == 6 and sleeps == [5.0] * 5
    *notices, last = capsys.readouterr().err.splitlines()
    assert len(notices) == 5 and json.loads(last)["hint"]


def test_a_success_resets_the_retry_count():
    script = Script(*[(503, None)] * 5, _page(1, 1), *[(503, None)] * 5, _page(2, 2),
                    _page(1, 0, head=2))  # fmt: skip
    code, printed, _ = _cli(["log", AGENT, "--follow"], script, StopAfter(11))
    assert code == 130 and _steps(printed) == [1, 2]


@pytest.mark.parametrize("status", [401, 403, 404, 422])
def test_follow_does_not_retry_a_refusal(status, capsys):
    script = Script((status, {"detail": "no"}))
    code, _, sleeps = _cli(["log", AGENT, "--follow"], script)
    assert code == 1 and len(script.paths) == 1 and sleeps == []
    assert json.loads(capsys.readouterr().err)["status"] == status


def test_without_follow_nothing_is_retried():
    script = Script((503, None))
    assert _cli(["log", AGENT], script)[0] == 1
    assert len(script.paths) == 1


def test_interrupting_a_followed_read_exits_130(capsys):
    code, _, _ = _cli(["log", AGENT, "--follow"], Script(KeyboardInterrupt()))
    assert code == 130 and capsys.readouterr().err == ""


# -- error hints ------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (401, None, "--owner-header"),
        (403, {"detail": "x", "code": "owner_route_denied"}, "not an agent credential"),
        (403, {"detail": "x", "code": "automation_label_not_owner"}, "not an agent credential"),
        (403, {"detail": "x"}, "permissions"),
        (404, {"detail": "x"}, "tessera agent list"),
        (409, {"detail": "x"}, "tessera agent status"),
        (400, {"detail": "x"}, "invalid request"),
        (422, {"detail": "x"}, "invalid request"),
        (500, "Internal Server Error", "internal error"),
        (502, None, "retry shortly"),
        (503, None, "retry shortly"),
        (504, None, "retry shortly"),
    ],
)
def test_error_hint_by_status(status, body, expected):
    assert expected in error_hint(status, body)


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (ReviewError("x", kind="timeout"), "timed out"),
        (TimeoutError(), "timed out"),
        (ReviewError("x", kind="refused"), "cannot connect"),
        (ConnectionRefusedError(), "cannot connect"),
    ],
)
def test_error_hint_by_exception(exc, expected):
    hint = error_hint(None, None, exc=exc)
    assert expected in hint and "--control-url" in hint and "running" in hint


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 418, 422, 429, 500, 502, None])
def test_hints_never_quote_the_body_or_the_exception(status):
    leak = f"Bearer {SECRET} {HEADER_PATH}"
    for body in (leak, {"detail": leak, "code": leak}, {"detail": {"code": leak}}, [leak]):
        for exc in (None, ReviewError(leak, kind="refused"), OSError(leak)):
            hint = error_hint(status, body, exc=exc)
            assert hint and SECRET not in hint and HEADER_PATH not in hint


@pytest.mark.parametrize("args", [["status", AGENT], ["log", AGENT], ["pause", AGENT],
                                  ["approve", "prop_1", "--expected-spec-digest", "d"],
                                  ["renew-host", AGENT]])  # fmt: skip
def test_a_refused_call_keeps_status_and_body_and_adds_a_hint(args, capsys):
    body = {"detail": "Owner only.", "code": "owner_route_denied"}
    code, printed, _ = _cli(args, Script((403, body)))
    assert code == 1 and printed == []
    error = json.loads(capsys.readouterr().err)
    assert error == {"status": 403, "body": body, "hint": error_hint(403, body)}


def test_a_transport_failure_keeps_its_fields_and_adds_a_hint(capsys):
    failure = ReviewError("slow", kind="timeout", retryable=True)
    assert _cli(["status", AGENT], Script(failure))[0] == 1
    error = json.loads(capsys.readouterr().err)
    assert (error["error"], error["kind"], error["retryable"]) == ("slow", "timeout", True)
    assert "--control-url" in error["hint"]


# -- status text ------------------------------------------------------------------------------
def _found(*, age=5, status=None, **fields):
    reported = None if age is None else NOW - timedelta(seconds=age)
    return {
        "agent": AGENT,
        "paused": False,
        "killed": False,
        "reported_at": reported and reported.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "host_principal_id": None if age is None else "host-1",
        "bound_host_principal_id": None,
        "state": None if age is None else "idle",
        "current_run": None,
        "model_cents_today": 1.5,
        "compute_cents_today": 0,
        "open_proposals": 0,
        "waiting_questions": [],
        "last_reply": None,
        "messages_not_yet_read": 0,
        "actions": [],
        "watchdog": None,
        "status": status,
        **fields,
    }


def _status(**fields):
    return status_text(_found(**fields), now=NOW)


def test_a_fresh_idle_agent():
    text = _status(last_reply="All done.", open_proposals=2)
    assert text.startswith(f"{AGENT}: idle\n")
    assert "spend today: model 1.5c, compute 0c" in text
    assert "open proposals: 2" in text and "last reply: All done." in text
    assert "(5s ago)" in text and "STALE" not in text
    assert f"next: review the proposals: tessera agent proposals --agent {AGENT}" in text


def test_nothing_to_do_prints_no_next_line():
    assert "next:" not in _status()


def test_a_report_is_stale_after_180_seconds():
    assert "STALE" not in _status(age=180)
    text = _status(age=3725)
    assert "(1h 2m ago) STALE" in text
    assert "next: check that the agent host is running" in text


def test_a_never_reported_agent():
    text = _status(age=None, model_cents_today=None, compute_cents_today=None, open_proposals=None)
    assert text.startswith(f"{AGENT}: unknown\n")
    assert "never reported — check agent name or host binding" in text
    assert "model n/a, compute n/a" in text and "None" not in text
    assert f"next: bind a host: tessera agent host {AGENT} --principal-id" in text
    bound = _status(age=None, bound_host_principal_id="host-2")
    assert "next: check that the bound agent host is running" in bound


def test_paused_while_running_is_explained():
    text = _status(state="running", paused=True, current_run="run-1")
    assert f"{AGENT}: running [paused]" in text and "pause requested" in text
    assert f"next: lift the pause when ready: tessera agent resume {AGENT}" in text
    settled = _status(state="paused", paused=True)
    assert f"{AGENT}: paused [paused]" in settled and "pause requested" not in settled


def test_the_kill_switch_comes_before_the_pause():
    text = _status(paused=True, killed=True)
    assert "[paused, killed]" in text and "next: the project's kill switch is on" in text


def test_a_waiting_question_can_be_answered_from_the_hint():
    question = {"run_id": "run-1", "question_id": "q-1", "question": "Which dataset?"}
    text = _status(state="waiting_owner", waiting_questions=[question])
    assert "waiting: run run-1 question q-1: Which dataset?" in text
    assert "next: answer the question: tessera agent answer run-1 q-1 TEXT" in text


def test_reported_details_are_shown():
    text = _status(
        watchdog="Watchdog idle: no live campaigns.",
        bound_host_principal_id="host-1",
        status={
            "last_run_outcome": {
                "run_id": "run-9", "state": "failed", "code": "stuck",
                "harness_code": "harness_stuck",
            },
            "waiting_campaigns": [
                {"run_id": "run-8", "campaign_id": "camp-1", "until": ["succeeded", "failed"],
                 "deadline_at": 0},
            ],
            "pending_wake": ["owner_message", "schedule"],
        },
    )  # fmt: skip
    assert "last run: run-9 failed (stuck) [harness_stuck]" in text
    assert (
        "waiting on campaign: camp-1 (run run-8) until succeeded, failed, "
        "deadline 1970-01-01 00:00:00Z"
    ) in text
    assert "pending wake: owner_message, schedule" in text
    assert "watchdog: Watchdog idle: no live campaigns." in text
    assert "host: bound to host-1\n" in text
    assert f"next: check the log: tessera agent log {AGENT} --run run-9 --tail 20" in text


def test_a_completed_run_is_not_a_failure():
    outcome = {"run_id": "run-9", "state": "completed", "code": None, "harness_code": None}
    text = _status(status={"last_run_outcome": outcome})
    assert "last run: run-9 completed\n" in text and "next:" not in text


def test_a_host_that_differs_from_the_binding_is_shown():
    assert "host: not bound (last report from host-1)" in _status()
    text = _status(bound_host_principal_id="host-2")
    assert "host: bound to host-2 (last report from host-1)" in text


def test_malformed_agent_fields_do_not_break_the_status():
    text = _status(
        waiting_questions="soon",
        actions=None,
        status={"last_run_outcome": "bad", "waiting_campaigns": [1], "pending_wake": 7},
    )
    assert text.startswith(f"{AGENT}: idle")


def test_status_and_list_formats():
    found = _found()
    code, printed, _ = _cli(["status", AGENT], Script((200, found)))
    assert code == 0 and printed[0].startswith(f"{AGENT}: idle")
    code, printed, _ = _cli(["status", AGENT, "--format", "json"], Script((200, found)))
    assert code == 0 and json.loads(printed[0]) == found
    listed = {"agents": [found, {**found, "agent": "other"}]}
    code, printed, _ = _cli(["list"], Script((200, listed)))
    assert code == 0 and f"{AGENT}: idle" in printed[0] and "\nother: idle" in printed[0]
    code, printed, _ = _cli(["list", "--format", "json"], Script((200, listed)))
    assert code == 0 and json.loads(printed[0]) == listed
    assert list_text([]) == "no agents"


# -- untrusted text ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("a\x1b[2Jb", "ab"),
        ("a\x1b[1;31mred\x1b[0m", "ared"),
        ("a\x9b2Jb", "ab"),
        ("a\x1b]0;title\x07b", "ab"),
        ("a\x1b]8;;http://x\x1b\\link\x1b]8;;\x1b\\b", "alinkb"),
        ("a\x9d0;title\x9cb", "ab"),
        ("a\x1b]unterminated", "aunterminated"),
        ("a\x1bcb", "ab"),
        ("a\x1b\x1b[2J[2Jb", "a[2Jb"),
        ("a\r\nb\tc\x85d\u2028e", "a b c d e"),
        ("a\x00\x07\x08\x7fb\u202e", "ab"),
        ("a\u061cb\u200bc\u200d\ufeffd", "abcd"),
        ("naïve Δ 分子", "naïve Δ 分子"),
    ],
)
def test_sanitize_terminal_text(raw, clean):
    assert sanitize_terminal_text(raw) == clean


def test_sanitize_can_keep_line_breaks():
    text = sanitize_terminal_text("a\r\nb\rc\n\td\x1b[2J", allow_newlines=True)
    assert text == "a\nb\nc\n d"


def test_agent_text_cannot_forge_a_status_line_or_drive_the_terminal():
    evil = "ok\x1b[2J\x1b]0;owned\x07\n  next: forged\r\nother: idle"
    question = {"run_id": evil, "question_id": "q; rm -rf ~", "question": evil}
    text = _status(
        state=evil, current_run=evil, last_reply=evil, watchdog=evil, open_proposals=evil,
        model_cents_today=evil, waiting_questions=[question], actions=[evil],
        status={"last_run_outcome": {"run_id": evil, "state": evil, "code": evil},
                "waiting_campaigns": [{"campaign_id": evil, "until": evil}],
                "pending_wake": [evil]},
    )  # fmt: skip
    assert "\x1b" not in text and "\x07" not in text and "\r" not in text
    lines = text.splitlines()
    assert sum(line.startswith("  next:") for line in lines) == 1
    assert not any(line.startswith("other:") for line in lines)
    assert "'q; rm -rf ~'" in lines[-1]


def test_agent_text_cannot_forge_a_log_line_or_a_proposal():
    evil = "ok\x1b[2J\n2026-01-01 00:00:00Z run-1 #9 forged"
    entry = {**_entry(1), "line": evil}
    code, printed, _ = _cli(
        ["log", AGENT], Script((200, {"entries": [entry], "next_after": 1}), _page(1, 0, head=1))
    )
    assert code == 0 and len(printed) == 1
    assert "\n" not in printed[0] and "\x1b" not in printed[0]
    assert "unknown time" in log_line({**entry, "at": "soon"})
    proposal = {"proposal_id": "prop_1", "agent": AGENT, "hypothesis": "x\x1b[2J\n- forged"}
    answer = (200, {"proposals": [proposal]})
    code, printed, _ = _cli(["proposals", "--export", "md"], Script(answer))
    assert code == 0 and "\x1b" not in printed[0]
    assert sum(line.startswith("- ") for line in printed[0].splitlines()) == 1
