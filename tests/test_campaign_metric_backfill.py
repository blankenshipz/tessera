"""ADR 0239 backfill: a read-only re-check of succeeded attempts. Fakes only."""

from __future__ import annotations

import json
import sqlite3

import pytest
from campaign_runner_harness import World, dump, stage_spec

from tessera_control.campaign_metric_backfill import (
    OverlayError,
    open_read_only,
    parse_overlay,
    verify_stored_attempts,
)
from tessera_control.cli import main

METRICS = [
    {"name": "score", "path": "data.json", "json_pointer": "/score"},
    {"name": "extra", "path": "data.json", "json_pointer": "/extra"},
]


def _succeeded(tmp_path):
    world = World(tmp_path)
    spec = world.env.spec()
    spec["stages"] = [stage_spec(world.env, "s1", metrics=METRICS)]
    cid = world.campaign(spec)["id"]
    world.tick_all(cid)
    assert world.status(cid) == "succeeded", dump(world, cid)
    return world, cid


def _snapshot(world):
    attempts = [tuple(row) for row in world.env.query("SELECT * FROM campaign_stage_attempts")]
    return attempts, world.env.query("SELECT count(*) AS n FROM events")[0]["n"]


def _verify(world, overlay=None, ids=None):
    connection = open_read_only(world.env.state / "tessera.sqlite3")
    try:
        return verify_stored_attempts(
            connection, ids, parse_overlay(overlay) if overlay is not None else None
        )
    finally:
        connection.close()


def test_complete_metrics_without_overlay_nothing_fails(tmp_path):
    world, cid = _succeeded(tmp_path)
    before = _snapshot(world)
    report = _verify(world)
    assert report["checked"] == 1 and report["would_fail_count"] == 0
    assert report["campaigns"][0]["stages"]["s1"] == {"checked": 1, "would_fail": 0}
    assert _snapshot(world) == before


def test_overlay_range_and_completion_violations_are_reported_without_writes(tmp_path):
    world, cid = _succeeded(tmp_path)
    before = _snapshot(world)
    overlay = {
        "s1": {
            "metrics": {"score": {"minimum": 5}},
            "completion": [{"metric": "score", "op": "ge", "value": 10}],
        }
    }
    report = _verify(world, overlay, [cid])
    assert report["would_fail_count"] == 1
    (entry,) = report["would_fail"]
    assert entry["campaign_id"] == cid and entry["stage_key"] == "s1" and entry["attempt"] == 1
    assert any("below minimum" in p for p in entry["problems"])
    assert any("completion check" in p for p in entry["problems"])
    assert _snapshot(world) == before
    assert world.status(cid) == "succeeded"


def test_a_missing_required_metric_is_reported(tmp_path):
    world, cid = _succeeded(tmp_path)
    report = _verify(world, {"s1": {"metrics": {"extra": {"required": True}}}})
    assert report["would_fail_count"] == 1
    assert report["would_fail"][0]["problems"] == ["required metric extra not recorded"]


@pytest.mark.parametrize(
    "overlay",
    [
        [],
        {"s1": {"unknown": 1}},
        {"s1": {"metrics": {"nope": {"required": True}}}},
        {"s1": {"metrics": {"score": {"bogus": 1}}}},
        {"s1": {"metrics": {"score": {"minimum": 5, "maximum": 1}}}},
        {"s1": {"completion": [{"metric": "score", "op": "ge"}]}},
        {"s1": {"completion": [{"metric": "ghost", "op": "ge", "value": 1}]}},
    ],
)
def test_a_bad_overlay_is_refused(tmp_path, overlay):
    world, cid = _succeeded(tmp_path)
    with pytest.raises(OverlayError):
        _verify(world, overlay)


def test_the_connection_is_read_only(tmp_path):
    world, _ = _succeeded(tmp_path)
    connection = open_read_only(world.env.state / "tessera.sqlite3")
    try:
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("UPDATE campaign_stage_attempts SET status='failed_permanent'")
    finally:
        connection.close()


def test_cli_exit_codes_and_json(tmp_path, capsys):
    world, cid = _succeeded(tmp_path)
    state = str(world.env.state)
    base = ["campaign", "verify-metrics", "--state-dir", state, "--campaign", cid]
    assert main(base) == 0
    assert json.loads(capsys.readouterr().out)["would_fail_count"] == 0
    overlay = tmp_path / "overlay.json"
    overlay.write_text(json.dumps({"s1": {"metrics": {"extra": {"required": True}}}}))
    assert main([*base, "--overlay", str(overlay)]) == 1
    assert json.loads(capsys.readouterr().out)["would_fail_count"] == 1
    overlay.write_text(json.dumps({"s1": {"bogus": 1}}))
    assert main([*base, "--overlay", str(overlay)]) == 1
    assert "error" in json.loads(capsys.readouterr().out)


def test_a_stored_integer_beyond_float_range_is_reported_as_json_not_a_traceback(tmp_path, capsys):
    world, cid = _succeeded(tmp_path)
    huge = json.dumps([{"name": "score", "value": 10**400}])
    with sqlite3.connect(world.env.state / "tessera.sqlite3") as connection:
        connection.execute("UPDATE campaign_stage_attempts SET measurements_json=?", (huge,))
    overlay = tmp_path / "overlay.json"
    overlay.write_text(json.dumps({"s1": {"metrics": {"score": {"required": True}}}}))
    base = ["campaign", "verify-metrics", "--state-dir", str(world.env.state), "--campaign", cid]
    assert main([*base, "--overlay", str(overlay)]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["would_fail_count"] == 1
    assert "not a finite number" in report["would_fail"][0]["problems"][0]
