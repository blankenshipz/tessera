"""The reasoning runtime's optional agent tool registry pin (ADR 0201)."""
# ruff: noqa: F811 - pytest fixtures imported from the runtime tests are parameters here

from __future__ import annotations

import json

import pytest
import test_anthropic_tool_runtime as runtime_tests
from test_anthropic_tool_runtime import creds, end_turn, make_profile, run_main  # noqa: F401

from tessera_agent import anthropic_messages
from tessera_agent import remote_reasoning_runtime as rr

PIN = "c" * 64


def _serve_toolset(monkeypatch, digest=PIN, refuse=False):
    seen = []
    original = runtime_tests.Control.call

    def call(self, method, path, body=None, key=None):
        if path == "/agent-tools/toolset":
            seen.append((method, body))
            if refuse:
                raise rr.RuntimeBlocked("endpoint_unavailable_or_invalid")
            return {"catalog_digest": digest, "names": body["names"], "tools": []}
        return original(self, method, path, body, key)

    monkeypatch.setattr(runtime_tests.Control, "call", call)
    return seen


def test_a_matching_registry_pin_runs_and_asks_for_exactly_the_allowed_names(
    tmp_path,
    creds,
    monkeypatch,
    capsys,
):
    seen = _serve_toolset(monkeypatch)
    code, built = run_main(
        tmp_path, creds, monkeypatch, make_profile(tool_registry_digest=PIN), [end_turn()]
    )
    capsys.readouterr()
    assert code == 0 and built
    assert seen == [("POST", {"names": ["tessera_propose", "tessera_search"]})]


@pytest.mark.parametrize("serve", [{"digest": "d" * 64}, {"refuse": True}])
def test_a_changed_or_refused_registry_pin_halts_before_any_model_call(
    tmp_path,
    creds,
    monkeypatch,
    capsys,
    serve,
):
    _serve_toolset(monkeypatch, **serve)
    code, built = run_main(
        tmp_path, creds, monkeypatch, make_profile(tool_registry_digest=PIN), [end_turn()]
    )
    receipt = json.loads(capsys.readouterr().out)
    assert code == 2
    assert (receipt["state"], receipt["reason"]) == ("stop_acknowledged", "catalog_digest_mismatch")
    assert receipt["model_calls"] == [] and built[0][0].sent == 0


def test_without_a_registry_pin_the_runtime_never_asks(tmp_path, creds, monkeypatch, capsys):
    seen = _serve_toolset(monkeypatch)
    code, _ = run_main(tmp_path, creds, monkeypatch, make_profile(), [end_turn()])
    capsys.readouterr()
    assert code == 0 and seen == []


def test_the_registry_pin_must_be_a_digest_and_needs_tools():
    validate = anthropic_messages.validate_anthropic_profile
    validate(make_profile(tool_registry_digest=PIN))
    with pytest.raises(ValueError, match="anthropic_tool_catalog_invalid"):
        validate(make_profile(tool_registry_digest="not-a-digest"))
    with pytest.raises(ValueError, match="anthropic_tool_catalog_invalid"):
        validate(make_profile(tools=(), tool_registry_digest=PIN))
