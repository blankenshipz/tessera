"""ADR 0305: the guardian re-reads a small closed tunables file without a restart.

Only ``first_call_deadline_seconds`` is hot. The serve loop stats the file each pass and
re-reads it on change through the same validator as ``--check-config``; an invalid file keeps
the last good value and is a finding in the health file; frames already assigned when the value
changes count from the change (later, never earlier). No tunables file: today's behaviour."""

from __future__ import annotations

import json
import os

import pytest
from test_guardian_startup_check import good_config, home, no_network, write_config  # noqa: F401
from test_salad_guardian_config import minimal
from test_salad_never_allocated import _service, step
from test_salad_never_allocated import world as _guardian_world  # noqa: F401

from tessera_control import salad_safety_service as guardian_service
from tessera_control.exit_codes import CONFIG_REFUSED, OK
from tessera_control.salad_guardian import START_SILENT_REASON
from tessera_control.salad_safety_service import (
    GUARDIAN_TUNABLES,
    GuardianHealth,
    GuardianTunables,
    serve,
    validate_guardian_config,
    validate_guardian_tunables,
)

FIRST_CALL = 300


@pytest.fixture
def world(_guardian_world):  # noqa: F811
    return _guardian_world


def _write(path, doc, mode=0o600):
    path.write_text(doc if isinstance(doc, str) else json.dumps(doc))
    os.chmod(path, mode)
    return path


def _bump(path):
    """A rewrite inside one mtime tick still changes the signature (size or mtime_ns)."""
    info = os.stat(path)
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))


# -- the closed set and its validator ---------------------------------------------------------


def test_only_the_first_call_deadline_is_hot():
    assert GUARDIAN_TUNABLES == frozenset({"first_call_deadline_seconds"})
    for key in ("total_cap_cents", "max_open_billable_frames", "credential_version", "width"):
        with pytest.raises(ValueError, match="unknown_tunables_key"):
            validate_guardian_tunables({key: 1})


@pytest.mark.parametrize("value", [299, 3601, 1.5, True, "900"])
def test_the_reload_validator_refuses_what_the_config_refuses(value):
    with pytest.raises(ValueError, match="invalid_first_call_deadline"):
        validate_guardian_tunables({"first_call_deadline_seconds": value})
    with pytest.raises(ValueError):
        validate_guardian_config(minimal() | {"first_call_deadline_seconds": value})


def test_valid_tunables():
    assert validate_guardian_tunables({}) == {}
    assert validate_guardian_tunables({"first_call_deadline_seconds": None}) == {
        "first_call_deadline_seconds": None
    }
    assert validate_guardian_tunables({"first_call_deadline_seconds": 600}) == {
        "first_call_deadline_seconds": 600
    }
    with pytest.raises(ValueError, match="tunables_not_an_object"):
        validate_guardian_tunables([])


def test_absent_tunables_file_builds_todays_service_arguments():
    assert validate_guardian_config(minimal()) == validate_guardian_config(
        minimal() | {"tunables_file": None}
    )
    assert "tunables_file" not in validate_guardian_config(minimal() | {"tunables_file": "/x"})


# -- the guardian clock: later, never earlier -------------------------------------------------


def _assigned(world, first_call):
    clock, seen, stops, make = world
    guardian = make(first_call_seconds=first_call, custody_work_started=lambda op: False)
    seen.update(count=1, started=True, allocation="machine-1", state="pending")
    step(guardian, clock, 5)
    return guardian


def test_switching_on_counts_already_assigned_frames_from_the_switch(world):
    clock, seen, stops, make = world
    guardian = _assigned(world, None)
    assert step(guardian, clock, 2000)["stop_cause"] is None and not stops
    assert guardian.set_first_call_seconds(FIRST_CALL, clock[0]) is True
    # Assigned 2000 s ago, but never cut at once: the clock starts at the switch.
    assert step(guardian, clock, FIRST_CALL - 10)["stop_cause"] is None and not stops
    status = step(guardian, clock, 15)
    assert status["stop_cause"] == START_SILENT_REASON and stops
    assert FIRST_CALL <= status["start_silent"]["elapsed_seconds"] < FIRST_CALL + 15


def test_lowering_never_cuts_at_once_and_raising_only_stops_later(world):
    clock, seen, stops, make = world
    guardian = _assigned(world, 900)
    step(guardian, clock, 800)
    guardian.set_first_call_seconds(FIRST_CALL, clock[0])
    assert step(guardian, clock, FIRST_CALL - 10)["stop_cause"] is None and not stops
    guardian.set_first_call_seconds(3600, clock[0])
    assert step(guardian, clock, 900)["stop_cause"] is None and not stops


def test_the_same_value_never_moves_the_clock(world):
    clock, seen, stops, make = world
    guardian = _assigned(world, FIRST_CALL)
    step(guardian, clock, FIRST_CALL - 20)
    assert guardian.set_first_call_seconds(FIRST_CALL, clock[0]) is False
    assert step(guardian, clock, 25)["stop_cause"] == START_SILENT_REASON


def test_switching_off_stops_nothing(world):
    clock, seen, stops, make = world
    guardian = _assigned(world, FIRST_CALL)
    step(guardian, clock, FIRST_CALL - 20)
    guardian.set_first_call_seconds(None, clock[0])
    assert step(guardian, clock, 3000)["stop_cause"] is None and not stops


@pytest.mark.parametrize("value", [299, 3601, 1.5, True])
def test_the_guardian_refuses_an_out_of_range_reload(world, value):
    clock, seen, stops, make = world
    guardian = _assigned(world, FIRST_CALL)
    with pytest.raises(ValueError):
        guardian.set_first_call_seconds(value, clock[0])
    assert guardian.first_call_seconds == FIRST_CALL and guardian.first_call_changed_at is None


# -- the reload against a real service --------------------------------------------------------


@pytest.fixture
def svc(tmp_path):
    (tmp_path / "state").mkdir()
    service = _service(tmp_path / "state", first_call_deadline_seconds=None)
    yield service
    service.close()


def _capacity(service):
    return service.admin({"operation": "open_frames", "reservation": "a" * 64})


def test_without_a_tunables_file_the_capacity_answer_is_unchanged(svc):
    assert svc.tunables_report is None
    assert "tunables" not in _capacity(svc)


def test_a_changed_file_is_reloaded_and_shown(svc, tmp_path):
    path = _write(tmp_path / "tunables.json", {})
    tunables = GuardianTunables(path, None)
    assert tunables.poll(svc) is False  # first read: config value, nothing changed
    assert _capacity(svc)["tunables"] == {
        "first_call_deadline_seconds": None,
        "first_call_deadline_source": "config",
        "file_finding": None,
        "loaded_at": tunables.loaded_at,
    }
    _write(path, {"first_call_deadline_seconds": 600})
    _bump(path)
    assert tunables.poll(svc) is True
    assert svc.guardian.first_call_seconds == 600 and svc.first_call_deadline_seconds == 600
    answer = _capacity(svc)["tunables"]
    assert answer["first_call_deadline_seconds"] == 600
    assert answer["first_call_deadline_source"] == "tunables_file"
    assert tunables.poll(svc) is False  # unchanged size and time: no re-read
    _write(path, {})  # the key removed: back to the config's value
    _bump(path)
    assert tunables.poll(svc) is True and svc.guardian.first_call_seconds is None
    assert _capacity(svc)["tunables"]["first_call_deadline_source"] == "config"


@pytest.mark.parametrize(
    "bad",
    [
        {"first_call_deadline_seconds": 30},
        {"total_cap_cents": 1},
        {"max_open_billable_frames": 4},
        "not json",
        '{"first_call_deadline_seconds": 600, "first_call_deadline_seconds": 700}',
    ],
)
def test_an_invalid_file_keeps_the_last_good_value_with_a_finding(svc, tmp_path, bad, capsys):
    path = _write(tmp_path / "tunables.json", {"first_call_deadline_seconds": 600})
    tunables = GuardianTunables(path, None)
    tunables.poll(svc)
    cap, frames = svc.total_cap_cents, svc.max_open_billable_frames
    _write(path, bad)
    _bump(path)
    assert tunables.poll(svc) is True
    assert svc.guardian.first_call_seconds == 600
    assert (svc.total_cap_cents, svc.max_open_billable_frames) == (cap, frames)
    report = _capacity(svc)["tunables"]
    assert report["first_call_deadline_seconds"] == 600 and report["file_finding"]
    assert "30" not in report["file_finding"] and "total_cap" not in report["file_finding"]
    assert "tunables_refused" in capsys.readouterr().err
    _write(path, {"first_call_deadline_seconds": 900})  # a fixed file clears the finding
    _bump(path)
    assert tunables.poll(svc) is True
    assert _capacity(svc)["tunables"]["file_finding"] is None
    assert svc.guardian.first_call_seconds == 900


def test_an_unsafe_or_missing_file_keeps_the_last_good_value(svc, tmp_path):
    path = _write(tmp_path / "tunables.json", {"first_call_deadline_seconds": 600})
    tunables = GuardianTunables(path, None)
    tunables.poll(svc)
    os.chmod(path, 0o644)
    _bump(path)
    assert tunables.poll(svc) is True and svc.guardian.first_call_seconds == 600
    assert tunables.finding
    path.unlink()
    tunables.poll(svc)
    assert svc.guardian.first_call_seconds == 600 and tunables.finding


# -- the serve loop and the health file -------------------------------------------------------


class _Server:
    timeout = 0

    def handle_request(self):
        pass


def test_the_serve_loop_reloads_and_writes_the_finding_to_health(svc, tmp_path):
    path = _write(tmp_path / "tunables.json", {"first_call_deadline_seconds": 600})
    tunables = GuardianTunables(path, None)
    health_path = tmp_path / "health.json"
    health = GuardianHealth(health_path, interval=3600)
    passes = []

    def shutdown():
        passes.append(1)
        if len(passes) == 2:
            _write(path, {"first_call_deadline_seconds": 1})
            _bump(path)
        return len(passes) > 3

    serve(svc, _Server(), shutdown=shutdown, health=health, tunables=tunables)
    document = json.loads(health_path.read_text())
    assert document["tunables"]["first_call_deadline_seconds"] == 600
    assert document["tunables"]["first_call_deadline_source"] == "tunables_file"
    assert document["tunables"]["file_finding"] == "invalid_first_call_deadline"
    assert svc.guardian.first_call_seconds == 600


def test_health_without_tunables_keeps_its_shape(tmp_path):
    health = GuardianHealth(tmp_path / "health.json")
    health.write("running")
    assert "tunables" not in json.loads((tmp_path / "health.json").read_text())


# -- startup and --check-config ---------------------------------------------------------------


def test_check_config_validates_the_tunables_file(home, capsys):  # noqa: F811
    tunables = _write(home / "tunables.json", {"first_call_deadline_seconds": 600})
    path = write_config(home, {**good_config(home), "tunables_file": str(tunables)})
    assert guardian_service.main(["--check-config", "--config", path]) == OK
    document = json.loads(capsys.readouterr().out)
    assert document["guardian"]["first_call_deadline_seconds"] == 600
    _, params, resolver = guardian_service.prepare_guardian_startup(path)
    resolver.close()
    assert params["first_call_deadline_seconds"] == 600
    _write(tunables, {"first_call_deadline_seconds": 30})
    assert guardian_service.main(["--check-config", "--config", path]) == CONFIG_REFUSED
    err = capsys.readouterr().err.strip()
    assert err == "tunables_file_refused: invalid_first_call_deadline"
    tunables.unlink()
    assert guardian_service.main(["--check-config", "--config", path]) == CONFIG_REFUSED


def test_check_config_without_a_tunables_file_is_unchanged(home, capsys):  # noqa: F811
    path = write_config(home, good_config(home))
    assert guardian_service.main(["--check-config", "--config", path]) == OK
    assert "first_call_deadline_seconds" not in json.loads(capsys.readouterr().out)["guardian"]
