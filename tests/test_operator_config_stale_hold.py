"""A stale, unreadable or invalid operator config holds a Salad stage (ADR 0304).

The hold is recorded once per spell (``campaign.stage_waiting_operator_config_stale``, reason
``operator_config_stale``), uses no attempt number, reserves and sends nothing, and clears by
itself once the files match a config the process read (the edit undone, the file readable
again, or a restart that records the fresh files). A file that is present and readable but no
longer valid also holds, and is named ``invalid`` on the hold. A credential version mismatch
holds the stage too. Nothing fails with ``operator_config_stale``.
"""

from __future__ import annotations

import json
import logging

import pytest
from salad_campaign_fixture import SaladWorld, salad_provider_reset  # noqa: F401

from tessera_control import operator_config_freshness as fresh

HELD = "campaign.stage_waiting_operator_config_stale"
CLEARED = "campaign.stage_operator_config_hold_cleared"
REFUSED = "campaign.stage_operator_config_stale"


@pytest.fixture(autouse=True)
def _clean():
    fresh.clear()
    yield
    fresh.clear()


def _profiles_file(tmp_path, country):
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps({"profiles": [{"name": "cpu-2c-4g", "country": country}]}))
    return path


def _strict(path):
    """A loader that refuses anything but a profiles document (the served file's own check)."""
    document = json.loads(path.read_text())
    if not isinstance(document.get("profiles"), list):
        raise ValueError("not a profiles document")
    return document


def _record(path):
    fresh.record([path], validators={path: _strict})


def _stage(world):
    return world.row(
        "SELECT status, attempts_used FROM campaign_stages WHERE campaign_id=?",
        world.campaign_id,
    )


def _campaign(world):
    return world.row(
        "SELECT status, stop_reason, held_cents FROM campaigns WHERE id=?", world.campaign_id
    )


def _assert_held_not_failed(world, attempts_used=0):
    stage = _stage(world)
    assert stage["status"] != "failed"
    assert stage["attempts_used"] == attempts_used  # no attempt number consumed by the hold
    campaign = _campaign(world)
    assert campaign["status"] == "running" and campaign["stop_reason"] is None
    assert world.events(REFUSED) == []


# -- the freshness table ------------------------------------------------------------------


def test_launch_check_holds_every_stale_case_and_names_an_invalid_file(tmp_path):
    path = _profiles_file(tmp_path, "US")
    _record(path)
    assert fresh.launch_check("cpu-2c-4g", None) is None
    _profiles_file(tmp_path, "GB")  # a valid edit: held until restart (or undone)
    found = fresh.launch_check("cpu-2c-4g", None)
    assert (found.code, found.hold, found.files) == (
        "operator_config_stale",
        True,
        ("profiles.json",),
    )
    path.write_text("{not json")  # present and readable but invalid: still held, named
    found = fresh.launch_check("cpu-2c-4g", None)
    assert (found.code, found.hold, found.invalid) == (
        "operator_config_stale",
        True,
        ("profiles.json",),
    )
    path.unlink()  # removed: held
    assert fresh.launch_check("cpu-2c-4g", None).hold is True
    _profiles_file(tmp_path, "US")  # the recorded bytes again: fresh
    assert fresh.launch_check("cpu-2c-4g", None) is None
    # The code-only reading is unchanged for every stale case.
    _profiles_file(tmp_path, "GB")
    assert fresh.launch_problem("cpu-2c-4g", None) == "operator_config_stale"


def test_an_unreadable_executor_copy_holds_and_a_differing_one_refuses(tmp_path):
    world = SaladWorld(tmp_path)
    profile = world.profiles.profiles[0]
    profiles_file = tmp_path / "executor-profiles.json"

    def write(**over):
        document = {
            "schema": "tessera.salad.campaign-profiles.v1",
            "profiles": [{**profile.model_dump(mode="json", by_alias=True), **over}],
        }
        profiles_file.write_text(json.dumps(document))
        profiles_file.chmod(0o600)

    write()
    config = tmp_path / "executor.json"
    config.write_text(json.dumps({"profiles_file": str(profiles_file), "profile": profile.name}))
    config.chmod(0o600)
    fresh.record([], executor_config=config)
    assert fresh.launch_check(profile.name, profile) is None
    profiles_file.unlink()  # the executor's copy cannot be read now
    found = fresh.launch_check(profile.name, profile)
    assert (found.code, found.hold) == ("operator_config_stale", True)
    write(country="ZZ")  # readable, and different from start: held as stale (ADR 0313)
    found = fresh.launch_check(profile.name, profile)
    assert (found.code, found.hold) == ("operator_config_stale", True)
    assert found.files == ("executor-profiles.json",)
    fresh.record([], executor_config=config)  # a restart on a copy that differs: refused
    found = fresh.launch_check(profile.name, profile)
    assert (found.code, found.hold) == ("operator_profile_mismatch", False)
    write()
    fresh.record([], executor_config=config)
    assert fresh.launch_check(profile.name, profile) is None


def _executor_files(tmp_path):
    """An executor config naming an absolute profiles file, recorded with the executor-config
    validator ``tessera serve`` registers (``cli._operator_config_validators``)."""
    import argparse

    from tessera_control.cli import _operator_config_validators

    world = SaladWorld(tmp_path)
    profile = world.profiles.profiles[0]
    profiles_file = tmp_path / "executor-profiles.json"
    document = {
        "schema": "tessera.salad.campaign-profiles.v1",
        "profiles": [profile.model_dump(mode="json", by_alias=True)],
    }
    profiles_file.write_text(json.dumps(document))
    profiles_file.chmod(0o600)
    config = tmp_path / "executor.json"
    config.write_text(json.dumps({"profiles_file": str(profiles_file), "profile": profile.name}))
    config.chmod(0o600)
    arguments = argparse.Namespace(
        campaign_providers=None,
        salad_campaign_profiles=None,
        provider_trust=None,
        salad_executor_config=config,
    )
    fresh.record([], executor_config=config, validators=_operator_config_validators(arguments))
    assert fresh.launch_check(profile.name, profile) is None
    return profile, config, profiles_file


def test_an_unparseable_executor_config_does_not_retire_a_removed_profiles_file(tmp_path):
    """ADR 0313 nit: a config that cannot be parsed names no other file, so the recorded
    profiles file is still the executor's copy and its removal is a fix-first item."""
    _profile, config, profiles_file = _executor_files(tmp_path)
    config.write_text("{not json")
    profiles_file.unlink()
    section = fresh.health()
    assert section["stale_files"] == ["executor-profiles.json", "executor.json"]
    assert section["fix_first_files"] == ["executor-profiles.json", "executor.json"]
    assert section["launch_only_files"] == ["executor-profiles.json", "executor.json"]
    assert "fix or restore the named file(s) first" in section["remedy"]
    assert str(tmp_path) not in json.dumps(section)


def test_an_unparseable_executor_config_keeps_an_invalid_profiles_file_named(tmp_path):
    profile, config, profiles_file = _executor_files(tmp_path)
    config.write_text("{not json")
    profiles_file.write_text('{"not": "profiles"}')
    found = fresh.launch_check(profile.name, profile)
    assert (found.code, found.hold) == ("operator_config_stale", True)
    assert found.files == ("executor-profiles.json", "executor.json")
    assert found.invalid == ("executor-profiles.json", "executor.json")


def test_a_validly_retargeted_config_still_retires_the_old_profiles_file(tmp_path):
    profile, config, profiles_file = _executor_files(tmp_path)
    new = tmp_path / "executor-profiles-v2.json"
    new.write_bytes(profiles_file.read_bytes())
    new.chmod(0o600)
    config.write_text(json.dumps({"profiles_file": str(new), "profile": profile.name}))
    profiles_file.unlink()
    section = fresh.health()
    assert section["stale_files"] == ["executor-profiles.json", "executor.json"]
    assert section["fix_first_files"] == [] and section["launch_only_files"] == []
    assert section["remedy"] == fresh.PROFILES_RESTART_REMEDY
    found = fresh.launch_check(profile.name, profile)
    assert (found.hold, found.invalid) == (True, ())


# -- before any attempt (scaffold) --------------------------------------------------------------


def test_a_stale_config_holds_the_stage_and_a_refresh_lets_it_route(tmp_path):
    path = _profiles_file(tmp_path, "US")
    world = SaladWorld(tmp_path)
    _record(path)
    _profiles_file(tmp_path, "GB")  # edited after start; still a valid document
    world.start()
    world.tick(6)
    (held,) = world.events(HELD)
    assert held["reason"] == "operator_config_stale"
    assert held["stage_key"] == "g1" and held["attempt"] is None and held["spell"] == 0
    assert held["files"] == ["profiles.json"]
    _assert_held_not_failed(world)
    assert world.attempt() is None
    assert _campaign(world)["held_cents"] == 0  # nothing reserved past the hold
    # The operator undoes the edit: the next pass reads a config that matches and goes on.
    _profiles_file(tmp_path, "US")
    world.tick_until(lambda: world.events("campaign.stage_awaiting_human") != [])
    (cleared,) = world.events(CLEARED)
    assert cleared["stage_key"] == "g1" and cleared["spell"] == 0
    assert len(world.events(HELD)) == 1
    assert _stage(world)["status"] != "failed"


def test_a_restart_on_the_fresh_files_clears_the_hold(tmp_path):
    path = _profiles_file(tmp_path, "US")
    world = SaladWorld(tmp_path)
    _record(path)
    path.unlink()  # removed after start
    world.start()
    world.tick(4)
    assert len(world.events(HELD)) == 1
    _assert_held_not_failed(world)
    _profiles_file(tmp_path, "GB")
    _record(path)  # what ``tessera serve`` does at its next start: the fresh config
    world.tick_until(lambda: world.events("campaign.stage_awaiting_human") != [])
    assert len(world.events(CLEARED)) == 1


def test_a_second_stale_spell_is_recorded_again(tmp_path):
    path = _profiles_file(tmp_path, "US")
    world = SaladWorld(tmp_path)
    _record(path)
    _profiles_file(tmp_path, "GB")
    world.start()
    world.tick(3)
    _profiles_file(tmp_path, "US")
    world.tick(2)
    assert len(world.events(CLEARED)) == 1
    _profiles_file(tmp_path, "GB")
    world.tick(3)
    assert [event["spell"] for event in world.events(HELD)] == [0, 1]


def test_a_present_but_invalid_config_holds_and_never_fails(tmp_path):
    path = _profiles_file(tmp_path, "US")
    world = SaladWorld(tmp_path)
    _record(path)
    path.write_text("{not json")
    world.start()
    world.tick(5)
    (held,) = world.events(HELD)
    assert held["invalid"] == ["profiles.json"]
    _assert_held_not_failed(world)
    assert world.attempt() is None


def test_the_first_detection_of_each_stale_state_is_logged_once_with_the_path(tmp_path, caplog):
    path = _profiles_file(tmp_path, "US")
    _record(path)
    _profiles_file(tmp_path, "GB")
    with caplog.at_level(logging.WARNING, logger=fresh.__name__):
        for _ in range(3):
            fresh.launch_check("cpu-2c-4g", None)
        lines = [r.getMessage() for r in caplog.records if r.name == fresh.__name__]
        assert len(lines) == 1
        assert str(path) in lines[0] and "GB" not in lines[0]  # the path, never contents
        _profiles_file(tmp_path, "DE")  # a different stale state: one more line
        fresh.launch_check("cpu-2c-4g", None)
        fresh.launch_check("cpu-2c-4g", None)
        lines = [r.getMessage() for r in caplog.records if r.name == fresh.__name__]
        assert len(lines) == 2


def test_a_restart_with_a_fresh_fingerprint_resumes_a_held_stage(tmp_path):
    """Held on an edited file, then control restarts on the edited (now fresh) files."""
    path = _profiles_file(tmp_path, "US")
    world = SaladWorld(tmp_path)
    _record(path)
    _profiles_file(tmp_path, "GB")
    world.start()
    world.tick(4)
    assert len(world.events(HELD)) == 1
    _assert_held_not_failed(world)
    _record(path)  # the restart records the edited files as the config read
    assert fresh.launch_check("cpu-2c-4g", None) is None
    world.tick_until(lambda: world.events("campaign.stage_awaiting_human") != [])
    assert len(world.events(CLEARED)) == 1
    _assert_held_not_failed(world)


# -- after the attempt exists, before the route starts ------------------------------------------


def test_a_hold_before_the_route_starts_keeps_the_attempt_and_sends_nothing(tmp_path):
    path = _profiles_file(tmp_path, "GB")
    world = SaladWorld(tmp_path)
    world.to_awaiting_review()
    _record(path)
    _profiles_file(tmp_path, "US")
    before = _campaign(world)["held_cents"]
    used = _stage(world)["attempts_used"]
    world.resolve_decisions()
    world.tick(12)
    held = world.events(HELD)
    assert len(held) == 1 and held[0]["attempt"] == 1
    assert world.phase() != "route_started"
    attempt = world.attempt()
    assert attempt["status"] not in {"failed", "running"} and attempt["operation_id"] is None
    _assert_held_not_failed(world, attempts_used=used)
    assert _campaign(world)["held_cents"] == before  # nothing admitted past the hold
    # A fresh config: the same attempt goes on to start its route.
    _profiles_file(tmp_path, "GB")
    world.tick_until_phase("route_started")
    assert world.attempt()["attempt"] == 1
    assert _stage(world)["attempts_used"] == used
    assert len(world.events(CLEARED)) == 1


def _holds(world):
    from tessera_control.agent_stage_status import stage_status
    from tessera_control.store import _connect

    connection = _connect(world.env.state / "tessera.sqlite3")
    try:
        (stage,) = stage_status(connection, world.campaign)["stages"]
        return stage["operator_holds"]
    finally:
        connection.close()


def test_stage_status_shows_an_open_hold_with_its_file_and_age_until_it_clears(tmp_path):
    """ADR 0304 addendum: the hold is visible (file and since when), and only while it stands."""
    path = _profiles_file(tmp_path, "US")
    world = SaladWorld(tmp_path)
    _record(path)
    _profiles_file(tmp_path, "GB")
    world.start()
    world.tick(3)
    (hold,) = _holds(world)
    assert hold["kind"] == "operator_config_stale" and hold["files"] == ["profiles.json"]
    assert hold["since"] and isinstance(hold["age_seconds"], int)
    _profiles_file(tmp_path, "US")
    world.tick(2)
    assert _holds(world) == []
    _profiles_file(tmp_path, "GB")  # a second spell is open again
    world.tick(3)
    assert [h["kind"] for h in _holds(world)] == ["operator_config_stale"]
