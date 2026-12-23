"""Bounds of a wave request, and a verified receipt the digest cannot read."""

from __future__ import annotations

import json

import pytest
from campaign_runner_harness import World
from fastapi.testclient import TestClient
from test_campaign_results_digest import _digest, _finish, _run_wave, _wave
from test_campaign_wave import codes, expand, headers, make_env, wave_body, wave_path

from tessera_control.api import create_app
from tessera_control.campaign_wave import (
    MAX_PARSED_TEMPLATE_DEPTH,
    MAX_SHOWN_NAME,
    MAX_TEMPLATE_DEPTH,
)
from tessera_control.store import canonical_digest


def _nested(levels: int, kind: str = "list"):
    value = "leaf"
    for _ in range(levels):
        value = [value] if kind == "list" else {"k": value}
    return value


def _deep_body(env, depth: int, kind: str = "list", **overrides) -> dict:
    """A wave whose template nests exactly ``depth`` objects and lists."""
    body = wave_body(env, **overrides)
    body["template"]["extra"] = _nested(depth - 1, kind)  # the template itself is one level
    return body


@pytest.fixture
def world(tmp_path):
    env = make_env(tmp_path)
    env.human("human")
    return env, TestClient(create_app(env.state), raise_server_exceptions=False)


@pytest.mark.parametrize("kind", ["list", "dict"])
def test_the_depth_bound_is_exact(tmp_path, kind):
    env = make_env(tmp_path)
    assert expand(_deep_body(env, MAX_TEMPLATE_DEPTH, kind))[1] == []
    items, problems = expand(_deep_body(env, MAX_TEMPLATE_DEPTH + 1, kind))
    assert items == [] and codes(problems) == {"template_too_deep"}
    assert problems[0]["path"] == "template"


@pytest.mark.parametrize("mode", ["campaigns", "stages"])
def test_a_deep_template_is_a_coded_refusal_on_both_routes(world, mode):
    env, client = world
    for depth in (MAX_TEMPLATE_DEPTH + 1, MAX_PARSED_TEMPLATE_DEPTH):
        body = _deep_body(env, depth, mode=mode)
        dry = client.post(wave_path(env, "/expand"), json=body, headers=headers("human"))
        assert dry.status_code == 200 and dry.json()["valid"] is False
        assert codes(dry.json()["errors"]) == {"template_too_deep"}
        real = client.post(wave_path(env), json=body, headers=headers("human", f"k{depth}"))
        assert real.status_code == 422 and real.json()["code"] == "wave_invalid"
        assert codes(real.json()["errors"]) == {"template_too_deep"}
    assert env.query("SELECT count(*) AS n FROM campaigns")[0]["n"] == 0


def test_a_template_too_deep_to_serialise_is_refused_and_never_a_500(world):
    env, client = world
    for depth in (MAX_PARSED_TEMPLATE_DEPTH + 1, 300, 900, 50_000):
        _refused_while_parsing(env, client, depth)


def _refused_while_parsing(env, client, depth):
    # Written as text: json.dumps itself cannot nest this far.
    text = json.dumps(wave_body(env)).replace(
        '"template": {', '"template": {"extra": ' + "[" * depth + "]" * depth + ", ", 1
    )
    for suffix in ("/expand", ""):
        response = client.post(
            wave_path(env, suffix),
            content=text,
            headers={**headers("human", "deep"), "Content-Type": "application/json"},
        )
        assert response.status_code in (400, 422), response.text
        assert len(response.content) < 2048


@pytest.mark.parametrize("value", [1, float("inf")])
def test_a_huge_parameter_name_is_cut_in_the_message(tmp_path, value):
    env = make_env(tmp_path)
    name = "n" * 100_000
    body = wave_body(env, arms=[{"name": "a", "params": {"rate": 1, name: value}}])
    (problem,) = expand(body)[1]
    assert problem["code"] == "parameter_invalid"
    assert "n" * MAX_SHOWN_NAME + "..." in problem["message"]
    assert "n" * (MAX_SHOWN_NAME + 1) not in problem["message"]


def test_a_short_parameter_name_is_shown_whole(tmp_path):
    env = make_env(tmp_path)
    name = "-" * MAX_SHOWN_NAME
    (problem,) = expand(wave_body(env, arms=[{"name": "a", "params": {"rate": 1, name: 2}}]))[1]
    assert repr(name) in problem["message"] and "..." not in problem["message"]


def _rewrite_receipt(env, campaign_id: str, **changes) -> str:
    """Store a changed receipt under its own matching digest, as another release might have."""
    for trigger in env.query(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='campaign_receipts'"
    ):
        env.execute(f"DROP TRIGGER {trigger['name']}")
    row = env.query("SELECT receipt_json FROM campaign_receipts WHERE campaign_id=?", campaign_id)
    receipt = json.loads(row[0]["receipt_json"]) | changes
    digest = canonical_digest(receipt)
    env.execute(
        "UPDATE campaign_receipts SET receipt_json=?, receipt_digest=? WHERE campaign_id=?",
        json.dumps(receipt),
        digest,
        campaign_id,
    )
    return digest


def test_a_verified_receipt_the_reader_cannot_read_is_reported(tmp_path):
    world = World(tmp_path)
    client, wave = _run_wave(world, seeds=[0])
    _finish(world, wave)
    first, second = wave["campaign_ids"]
    before = _digest(client, first)
    assert before["source"] == "receipt" and "receipt_error" not in before
    digest = _rewrite_receipt(world.env, first, version=99)
    found = _digest(client, first)
    assert found["receipt_error"]["code"] == "receipt_unreadable"
    assert found["receipt_error"]["receipt_digest"] == digest
    # The fields that existed keep their meaning: the numbers are the recorded rows'.
    assert (found["source"], found["receipt_digest"]) == ("recorded_state", None)
    assert found["stages"] == before["stages"]
    broken, fine = _wave(client, world.env).json()["campaigns"]
    assert broken["receipt_error"] == found["receipt_error"]
    assert fine["campaign_id"] == second and "receipt_error" not in fine


def test_a_campaign_without_a_receipt_has_no_receipt_error(world):
    env, client = world
    found = _digest(client, env.submit()["id"])
    assert found["source"] == "recorded_state" and "receipt_error" not in found
