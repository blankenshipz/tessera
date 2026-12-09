"""A reasoning run never acts with an owner principal's token (ADR 0202).

Before anything is bound or any model, harness or tool call is made, the supervisor reads who
its configured token is (``GET /me``) on the control endpoint it already uses and refuses a root
owner or a person's session with a configuration error. Synthetic only: a fake control plane, no
network, no API key, no model call.
"""

import json

import pytest
import test_anthropic_tool_runtime as tool_runtime
from test_anthropic_tool_runtime import creds, end_turn  # noqa: F401 - creds is a fixture
from test_reasoning_oneshot_exit import World, journal, start

import tessera_agent.remote_reasoning_runtime as rr

AGENT_ME = {"kind": "agent", "role": "agent", "credential_id": "cred_agent"}


def _whoami(monkeypatch, reply):
    """Answer ``GET /me`` on the fake control plane with ``reply`` (an exception is raised)."""
    original = tool_runtime.Control.call

    def call(self, method, path, body=None, key=None):
        if (method, path) == ("GET", "/me"):
            if isinstance(reply, Exception):
                raise reply
            return reply
        return original(self, method, path, body, key)

    monkeypatch.setattr(tool_runtime.Control, "call", call)


@pytest.mark.parametrize(
    "me",
    [
        {"kind": "local_owner", "role": "human", "parent_id": None},
        {"kind": "human_session", "role": "human"},
        {"kind": "something-new", "role": "human"},
    ],
)
def test_an_owner_or_person_token_is_refused_before_any_call(
    tmp_path,
    creds,  # noqa: F811
    monkeypatch,
    capsys,
    me,
):
    _whoami(monkeypatch, me)
    world = World()
    code = start(tmp_path, creds, monkeypatch, world, script=[end_turn()])
    captured = capsys.readouterr()
    assert code == rr.EXIT_CONFIG
    assert "owner_credential_refused" in captured.err
    assert world.built == [] and world.control_calls == ["/me"]
    assert journal(tmp_path) == ([], [])


def test_a_token_the_control_plane_cannot_identify_is_refused(
    tmp_path,
    creds,  # noqa: F811
    monkeypatch,
    capsys,
):
    _whoami(monkeypatch, rr.RuntimeBlocked("endpoint_unavailable_or_invalid"))
    world = World()
    code = start(tmp_path, creds, monkeypatch, world, script=[end_turn()])
    assert code == rr.EXIT_CONFIG
    assert "agent_token_unverified" in capsys.readouterr().err
    assert world.built == []


def test_an_agent_token_runs(tmp_path, creds, monkeypatch, capsys):  # noqa: F811
    _whoami(monkeypatch, AGENT_ME)
    world = World()
    assert start(tmp_path, creds, monkeypatch, world, script=[end_turn()]) == rr.EXIT_COMPLETED
    assert json.loads(capsys.readouterr().out)["state"] == "completed"
    assert world.control_calls[0] == "/me"


@pytest.mark.parametrize(
    ("me", "refused"),
    [
        ({"kind": "local_owner", "role": "human"}, "owner_credential_refused"),
        ({"kind": "human_session", "role": "human"}, "owner_credential_refused"),
        (["not", "a", "credential"], "agent_token_unverified"),
        (AGENT_ME, None),
    ],
)
def test_refuse_owner_credential_reads_only_the_whoami(me, refused):
    class Control:
        calls = []

        def call(self, method, path, body=None, key=None):
            self.calls.append((method, path, body, key))
            return me

    control = Control()
    if refused is None:
        rr.refuse_owner_credential(control)
    else:
        with pytest.raises(rr._Exit) as stop:
            rr.refuse_owner_credential(control)
        assert (stop.value.code, stop.value.reason) == (rr.EXIT_CONFIG, refused)
    assert control.calls == [("GET", "/me", None, None)]
