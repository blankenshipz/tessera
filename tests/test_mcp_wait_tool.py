"""``tessera_agent_wait`` (contract W6) and the talk tools' idempotency keys (G10).

Unit tests over a mock control transport: nothing here is evidence that a hosted agent ran.
"""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest
from mcp_required import require_mcp

require_mcp()

from mcp.server.fastmcp.exceptions import ToolError  # noqa: E402

from tessera_control.tool_registry_mcp_table import MCP_TOOLS  # noqa: E402
from tessera_mcp import agent_talk_tools as talk  # noqa: E402
from tessera_mcp.client import ControlClient  # noqa: E402
from tessera_mcp.config import Config  # noqa: E402
from tessera_mcp.server import create_server  # noqa: E402

IDLE = {"agent": "a", "state": "idle", "reported_at": "t0", "status": {"inbox_cursor": 1}}
RUNNING = {**IDLE, "state": "running", "reported_at": "t1"}


@pytest.fixture(autouse=True)
def fast_polls(monkeypatch):
    monkeypatch.setattr(talk, "WAIT_POLL_SECONDS", 0.01)


@pytest.fixture
def seat(tmp_path):
    reference = tmp_path / "token"
    reference.write_text("synthetic-person-token")
    reference.chmod(0o600)

    def make(handler):
        requests: list[httpx.Request] = []

        async def counted(request):
            requests.append(request)
            answer = handler(request, len(requests))
            return await answer if asyncio.iscoroutine(answer) else answer

        client = ControlClient(
            Config("http://127.0.0.1:8765", reference, "proj1", "dest"),
            httpx.MockTransport(counted),
        )
        server = create_server(client, agent_talk_tools=True)

        def call(tool="tessera_agent_wait", **arguments):
            if tool == "tessera_agent_wait":
                arguments = {"agent": "a", **arguments}
            result = asyncio.run(server.call_tool(tool, arguments))
            return result[1] if isinstance(result, tuple) else result

        return call, requests

    return make


def _ok(body):
    return httpx.Response(200, json=body)


def test_a_change_since_the_given_cursor_returns_at_once(seat):
    call, requests = seat(lambda request, n: _ok(RUNNING))
    found = call(cursor=talk.status_cursor(IDLE), timeout_seconds=300)
    assert found["changed"] is True and found["status"] == RUNNING
    assert found["cursor"] == talk.status_cursor(RUNNING) and found["polls"] == 1
    assert [(r.method, r.url.path) for r in requests] == [("GET", "/projects/proj1/agents/a")]


def test_it_returns_on_the_poll_that_sees_the_change(seat):
    call, requests = seat(lambda request, n: _ok(RUNNING if n >= 4 else IDLE))
    found = call(timeout_seconds=300)
    assert found["changed"] is True and found["polls"] == len(requests) == 4
    assert found["waited_seconds"] < 60  # nowhere near the cap


def test_a_heartbeat_that_moves_only_reported_at_is_not_a_change(seat):
    call, requests = seat(lambda request, n: _ok({**IDLE, "reported_at": f"t{n}"}))
    found = call(timeout_seconds=1)
    assert found["changed"] is False and len(requests) > 2
    assert found["status"]["reported_at"] == f"t{len(requests)}"  # still shown, as it was read


def test_the_timeout_answers_with_the_current_status(seat):
    call, _ = seat(lambda request, n: _ok(IDLE))
    started = time.monotonic()
    found = call(cursor=talk.status_cursor(IDLE), timeout_seconds=1)
    assert found["changed"] is False and found["status"] == IDLE
    assert found["cursor"] == talk.status_cursor(IDLE)
    assert found["waited_seconds"] >= 1 and time.monotonic() - started < 30


def test_a_wait_shorter_than_the_interval_still_reads_at_its_deadline(seat, monkeypatch):
    monkeypatch.setattr(talk, "WAIT_POLL_SECONDS", 60.0)
    call, _ = seat(lambda request, n: _ok(RUNNING if n == 2 else IDLE))
    found = call(timeout_seconds=1)
    assert found["changed"] is True and found["polls"] == 2


def test_a_hanging_read_does_not_hold_the_wait_open(seat, monkeypatch):
    monkeypatch.setattr(talk, "WAIT_LAST_READ_SECONDS", 0.1)

    async def hang():
        await asyncio.sleep(120)

    call, _ = seat(lambda request, n: _ok(IDLE) if n == 1 else hang())
    started = time.monotonic()
    found = call(timeout_seconds=1)
    assert found["changed"] is False and found["polls"] == 1
    assert time.monotonic() - started < 30


def test_a_hanging_first_read_is_abandoned_even_with_zero_seconds(seat, monkeypatch):
    monkeypatch.setattr(talk, "WAIT_LAST_READ_SECONDS", 0.1)

    async def hang():
        await asyncio.sleep(120)

    call, requests = seat(lambda request, n: hang())
    started = time.monotonic()
    with pytest.raises(ToolError, match="no agent status in time"):
        call(timeout_seconds=0)
    assert len(requests) == 1 and time.monotonic() - started < 30


@pytest.mark.parametrize("answers", [[["secret-detail"]], [17], [IDLE, "secret-detail"]])
def test_a_status_that_is_not_an_object_ends_the_wait(seat, answers):
    call, requests = seat(lambda request, n: _ok(answers[n - 1]))
    with pytest.raises(ToolError, match="not an object") as caught:
        call(timeout_seconds=300)
    assert len(requests) == len(answers) and "secret-detail" not in str(caught.value)


def test_zero_seconds_is_one_read(seat):
    call, requests = seat(lambda request, n: _ok(IDLE))
    found = call(timeout_seconds=0)
    assert found["changed"] is False and found["polls"] == len(requests) == 1


@pytest.mark.parametrize("seconds", [-1, talk.WAIT_MAX_SECONDS + 1])
def test_a_wait_outside_the_bounds_is_refused_before_any_request(seat, seconds):
    call, requests = seat(lambda request, n: _ok(IDLE))
    with pytest.raises(ToolError, match="0 to 300"):
        call(timeout_seconds=seconds)
    assert requests == []


@pytest.mark.parametrize("cursor", ["", "17", "status-short", "x" * 71])
def test_an_invented_cursor_is_refused_before_any_request(seat, cursor):
    call, requests = seat(lambda request, n: _ok(IDLE))
    with pytest.raises(ToolError, match="cursor must be one returned"):
        call(cursor=cursor)
    assert requests == []


def test_an_unknown_argument_is_refused_before_any_request(seat):
    call, requests = seat(lambda request, n: _ok(IDLE))
    with pytest.raises(ToolError, match=r'Unknown arguments: \["timeout"\]'):
        call(timeout=5)
    assert requests == []


@pytest.mark.parametrize("status", [403, 404])
def test_a_refusal_ends_the_wait(seat, status):
    call, requests = seat(lambda request, n: httpx.Response(status, json={"detail": "private"}))
    with pytest.raises(ToolError, match=f"HTTP {status}") as caught:
        call(timeout_seconds=300)
    assert len(requests) == 1 and "private" not in str(caught.value)


def test_it_is_declared_as_an_owner_read_with_a_shipped_cap(seat):
    declared = MCP_TOOLS["tessera_agent_wait"]
    assert (declared.group, declared.permission, declared.method) == (
        "agent_talk_tool",
        "owner",
        "GET",
    )
    assert "tessera_agent_wait" in talk.TOOLS
    assert talk.WAIT_DEFAULT_SECONDS <= talk.WAIT_MAX_SECONDS == 300


# -- idempotency keys (G10) --------------------------------------------------------------------

WRITES = [
    ("tessera_agent_say", {"text": "t"}),
    ("tessera_agent_answer", {"run_id": "r", "question_id": "q", "answer": "yes"}),
    ("tessera_agent_pause", {"reason": "r"}),
    ("tessera_agent_resume", {"reason": "r"}),
    ("tessera_agent_stop", {"reason": "r"}),
]


def _keys(requests):
    return [request.headers["idempotency-key"] for request in requests]


@pytest.fixture
def write(seat):
    """``seat`` for the write tools: the answer tool takes no agent."""

    def make(handler):
        call, requests = seat(handler)

        def send(tool, arguments, **extra):
            agent = {} if tool == "tessera_agent_answer" else {"agent": "a"}
            return call(tool, **agent, **arguments, **extra)

        return send, requests

    return make


@pytest.mark.parametrize("tool,arguments", WRITES)
def test_an_explicit_key_is_sent_and_named_when_the_outcome_is_unknown(write, tool, arguments):
    send, requests = write(lambda request, n: httpx.Response(503) if n == 1 else _ok({"n": n}))
    with pytest.raises(ToolError, match="Outcome unknown.*idempotency key my-key-1"):
        send(tool, arguments, idempotency_key="my-key-1")
    assert send(tool, arguments, idempotency_key="my-key-1") == {"n": 2}
    assert _keys(requests) == ["my-key-1", "my-key-1"]


@pytest.mark.parametrize("tool,arguments", WRITES)
@pytest.mark.parametrize("lost", [httpx.ReadTimeout, httpx.ConnectError])
def test_an_identical_retry_without_a_key_reuses_the_unresolved_one(write, tool, arguments, lost):
    def handler(request, n):
        if n <= 2:
            raise lost("secret-detail", request=request)
        return _ok({})

    send, requests = write(handler)
    for _ in range(2):
        with pytest.raises(ToolError) as caught:
            send(tool, arguments)
        assert _keys(requests)[0] in str(caught.value) and "secret-detail" not in str(caught.value)
    send(tool, arguments)  # answered
    send(tool, arguments)  # a new request, never a silent replay of the old answer
    first, second, third, fourth = _keys(requests)
    assert first == second == third != fourth


def test_a_definite_refusal_resolves_the_key_and_other_words_never_share_one(write):
    send, requests = write(lambda request, n: httpx.Response(409 if n == 1 else 503))
    for text in ("one", "one", "two"):
        with pytest.raises(ToolError):
            send("tessera_agent_say", {"text": text})
    assert len(set(_keys(requests))) == 3


def test_the_unresolved_keys_are_bounded(write, monkeypatch):
    monkeypatch.setattr(talk, "MAX_UNRESOLVED_KEYS", 2)
    send, requests = write(lambda request, n: httpx.Response(503))
    for text in ("one", "two", "three", "three", "one"):
        with pytest.raises(ToolError, match="Outcome unknown"):
            send("tessera_agent_say", {"text": text})
    one, _, three, three_again, one_again = _keys(requests)
    assert three == three_again and one != one_again


@pytest.mark.parametrize("resume_key", [None, "my-resume-1"])
@pytest.mark.parametrize("resume_status", [201, 409, 503])
def test_a_pause_after_a_resume_never_replays_the_lost_pause(write, resume_key, resume_status):
    """A replayed pause would answer 201 and leave the agent running, whether the resume between
    them was answered, refused or itself lost."""
    statuses = {1: 503, 2: resume_status}
    send, requests = write(lambda request, n: httpx.Response(statuses.get(n, 201), json={"n": n}))
    with pytest.raises(ToolError, match="Outcome unknown"):
        send("tessera_agent_pause", {"reason": "r"})
    extra = {} if resume_key is None else {"idempotency_key": resume_key}
    if resume_status == 201:
        send("tessera_agent_resume", {"reason": "r"}, **extra)
    else:
        with pytest.raises(ToolError):
            send("tessera_agent_resume", {"reason": "r"}, **extra)
    assert send("tessera_agent_pause", {"reason": "r"}) == {"n": 3}
    assert [request.url.path.rsplit("/", 1)[1] for request in requests] == [
        "pause", "resume", "pause"
    ]  # fmt: skip
    assert len(set(_keys(requests))) == 3


def test_a_control_verb_supersedes_only_the_same_agents_other_verbs(seat):
    call, requests = seat(lambda request, n: httpx.Response(503 if n <= 2 else 201, json={}))
    other_pause = ("tessera_agent_pause", {"agent": "b", "reason": "r"})
    message = ("tessera_agent_say", {"agent": "a", "text": "t"})
    for tool, arguments in (other_pause, message):
        with pytest.raises(ToolError, match="Outcome unknown"):
            call(tool, **arguments)
    call("tessera_agent_resume", agent="a", reason="r")
    for tool, arguments in (other_pause, message):
        call(tool, **arguments)
    keys = _keys(requests)
    assert keys[3:] == keys[:2]  # both retries are still replays


def test_an_unresolved_key_is_reused_for_a_bounded_time_only(write, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(talk, "_key_clock", lambda: now[0])
    send, requests = write(lambda request, n: httpx.Response(503))
    # Counted from when the key was made: a retry inside the window does not extend it.
    for elapsed in (0, talk.UNRESOLVED_KEY_SECONDS, talk.UNRESOLVED_KEY_SECONDS + 1):
        now[0] = 1000.0 + elapsed
        with pytest.raises(ToolError, match="Outcome unknown"):
            send("tessera_agent_pause", {"reason": "r"})
    first, inside, expired = _keys(requests)
    assert first == inside != expired
    assert talk.UNRESOLVED_KEY_SECONDS == 120
