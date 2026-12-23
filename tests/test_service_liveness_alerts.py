"""Agent-service liveness from health files, in ``/operator/health`` and ``tessera status``."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tessera_agent.delegated_approver import write_health as write_approver_health
from tessera_control import guardian_health, service_liveness, status_cli
from tessera_control.api import create_app
from tessera_control.store import initialize_state
from tessera_worker.service_loop import run_service

NOW = 1_000_000.0
CODES = {
    "agents": "agent_host_stale",
    "approver": "approver_stale",
    "reasoning": "reasoning_stale",
    "a2a-peer": "a2a_peer_stale",
}
NONE_HERE = {**dict.fromkeys(CODES, False), "salad-guardian": False}


def common(**over):
    base = {"schema": "tessera.service-health.v1", "state": "running", "last_loop_at": NOW - 5}
    return {**base, **over}


def approver(**over):
    return {"kind": "delegated_approver", "state": "ok", "code": None, "tick_at": NOW - 5, **over}


def write(path: Path, body) -> str:
    path.write_text(body if isinstance(body, str) else json.dumps(body))
    return str(path)


def configure(state: Path, services) -> None:
    write(state / service_liveness.CONFIG_FILE, {"services": services})


def report(state: Path, now: float = NOW):
    found = service_liveness.liveness(state, now=lambda: now)
    return found, service_liveness.alerts(found)


def status_of(path, **kwargs):
    kwargs.setdefault("now", lambda: NOW)
    return service_liveness.file_status(path, 60, **kwargs)["status"]


@pytest.mark.parametrize("name", CODES)
def test_each_service_is_healthy_when_fresh_and_critical_when_stale(tmp_path, name):
    path = write(tmp_path / "h.json", common())
    configure(tmp_path, {**NONE_HERE, name: {"path": path, "max_age_seconds": 60}})
    found, alerts = report(tmp_path)
    assert found["services"][name]["status"] == "healthy" and alerts == []
    _, alerts = report(tmp_path, NOW + 600)
    assert alerts == [
        {"code": CODES[name], "severity": "critical", "subject": name, "status": "stale"}
    ]


def test_the_default_age_is_120_seconds_for_the_approver_and_an_hour_for_others(tmp_path):
    entry = {"path": write(tmp_path / "a.json", approver(tick_at=NOW))}
    other = {"path": write(tmp_path / "o.json", common(last_loop_at=NOW))}
    configure(tmp_path, {**NONE_HERE, "approver": entry, "agents": other})
    assert report(tmp_path, NOW + 120)[1] == []
    assert [a["code"] for a in report(tmp_path, NOW + 121)[1]] == ["approver_stale"]
    configure(tmp_path, {**NONE_HERE, "approver": {**entry, "max_age_seconds": 600}})
    assert report(tmp_path, NOW + 121)[1] == []


def test_the_real_writers_are_read(tmp_path):
    path = tmp_path / "loop.json"
    waits = []

    def wait(_seconds):  # read it mid-loop, as control does
        waits.append(status_of(path, now=time.time))
        return False

    run_service(step=lambda: None, interval=0.1, once=False, health_file=path, name="agents",
                wait=wait, max_cycles=2)  # fmt: skip
    assert waits == ["healthy"]
    assert status_of(path, now=time.time) == "not_running"  # it stopped cleanly
    write_approver_health(tmp_path, approver())
    assert status_of(tmp_path / "health.json") == "healthy"


@pytest.mark.parametrize("state", ["degraded", "paused", "killed", "starting", "stopped"])
def test_a_fresh_approver_that_is_not_ok_is_a_warning_with_its_code(tmp_path, state):
    path = write(tmp_path / "h.json", approver(state=state, code="control_unreachable"))
    configure(tmp_path, {**NONE_HERE, "approver": {"path": path}})
    found, alerts = report(tmp_path)
    assert found["services"]["approver"]["reason"] == "control_unreachable"
    assert [(a["severity"], a["status"]) for a in alerts] == [("warning", "not_running")]


@pytest.mark.parametrize(
    "body",
    [
        "{not json",
        "[]",
        "null",
        "[" * 30000,
        " " * (65 * 1024),
        common(schema="other"),
        common(last_loop_at="x"),
        common(last_loop_at=True),
        '{"schema":"tessera.service-health.v1","state":"running","last_loop_at":NaN}',
        '{"schema":"tessera.service-health.v1","state":"running","last_loop_at":1'
        + "0" * 400
        + "}",
        approver(kind="agent"),
        approver(tick_at=None),
    ],
)
def test_malformed_files_are_reported_never_raised(tmp_path, body):
    assert status_of(write(tmp_path / "h.json", body)) == "malformed"


def test_missing_symlinked_fifo_and_future_files_are_not_healthy(tmp_path):
    assert status_of(tmp_path / "absent") == "missing"
    os.symlink(write(tmp_path / "h.json", common()), tmp_path / "link")
    assert status_of(tmp_path / "link") == "unreadable"
    os.mkfifo(tmp_path / "fifo")
    assert status_of(tmp_path / "fifo") == "unreadable"
    assert status_of(tmp_path) == "unreadable"
    assert status_of(write(tmp_path / "h.json", common(last_loop_at=NOW + 900))) == "stale"


def test_a_finished_one_shot_run_never_goes_stale_but_a_silent_one_does(tmp_path):
    path = write(tmp_path / "h.json", common(state="stopped"))
    entry = {"path": path, "max_age_seconds": 60}
    configure(tmp_path, {**NONE_HERE, "reasoning": entry})
    found, alerts = report(tmp_path, NOW + 9999)
    assert found["services"]["reasoning"]["status"] == "finished" and alerts == []
    configure(tmp_path, {**NONE_HERE, "agents": entry})
    assert report(tmp_path, NOW + 9999)[1][0]["code"] == "agent_host_stale"


def test_unconfigured_is_an_alert_and_false_silences_it(tmp_path):
    found, alerts = report(tmp_path)
    assert found == {"status": "not_configured"}
    unconfigured = {"code": "service_health_unconfigured", "severity": "warning"}
    assert alerts == [{**unconfigured, "subject": "agent-services"}]
    configure(tmp_path, {"agents": False, "approver": False, "reasoning": False})
    assert report(tmp_path)[1] == [{**unconfigured, "subject": "a2a-peer"}]
    configure(tmp_path, NONE_HERE)
    assert report(tmp_path)[1] == []


@pytest.mark.parametrize(
    "body",
    [
        "{bad",
        {},
        {"services": []},
        {"services": {"aprover": False}},
        {"services": {"salad-guardian": {"path": "/x"}}},
        {"services": {}, "extra": 1},
    ],
)
def test_an_invalid_config_is_critical(tmp_path, body):
    write(tmp_path / service_liveness.CONFIG_FILE, body)
    found, (alert,) = report(tmp_path)
    assert found == {"status": "config_invalid"}
    assert (alert["code"], alert["severity"]) == ("service_health_unconfigured", "critical")


@pytest.mark.parametrize(
    "entry",
    [None, True, 0, "x", {}, {"path": "relative"}, {"path": "/x\0"}, {"path": "/x", "age": 1}]
    + [{"path": "/x", "max_age_seconds": age} for age in (0, -1, 86401, "60", True)],
)
def test_an_invalid_entry_is_critical_for_its_service_only(tmp_path, entry):
    configure(tmp_path, {**NONE_HERE, "agents": entry})
    assert report(tmp_path)[1] == [
        {"code": "service_health_unconfigured", "severity": "critical", "subject": "agents"}
    ]


def test_guardian_alerts_when_unconfigured_only_if_asked(tmp_path):
    unset = guardian_health.guardian_status(tmp_path)
    assert guardian_health.alerts(unset) == []
    (alert,) = guardian_health.alerts(unset, warn_unconfigured=True)
    assert (alert["code"], alert["subject"]) == ("service_health_unconfigured", "salad-guardian")


def test_a_huge_number_in_the_guardian_file_is_malformed_not_a_crash(tmp_path):
    body = json.dumps(common()).replace(str(NOW - 5), "1" + "0" * 400)
    config = {"path": write(tmp_path / "h.json", body)}
    write(tmp_path / guardian_health.CONFIG_FILE, config)
    assert guardian_health.guardian_status(tmp_path, now=lambda: NOW)["status"] == "malformed"


def test_the_guardian_config_is_a_bounded_regular_file_never_a_link(tmp_path):
    config = tmp_path / guardian_health.CONFIG_FILE
    good = json.dumps({"path": write(tmp_path / "h.json", common())})
    invalid = {"status": "malformed", "reason": "guardian_health_config_invalid"}

    def status():
        return guardian_health.guardian_status(tmp_path, now=lambda: NOW)

    write(config, good)
    assert status()["status"] == "healthy"
    write(config, good + " " * (65 * 1024))
    assert status() == invalid
    config.unlink()
    config.symlink_to(write(tmp_path / "elsewhere.json", good))
    assert status() == invalid
    (tmp_path / "elsewhere.json").unlink()  # a dangling link is not "no config"
    assert status() == invalid
    config.unlink()
    os.mkfifo(config)  # must not block
    assert status() == invalid
    config.unlink()
    assert status() == {"status": "not_configured"}


def test_operator_health_carries_alerts_and_the_section_only_when_configured(tmp_path):
    state = tmp_path / "state"
    initialize_state(state)
    name, value = (state / "owner.header").read_text().strip().split(": ", 1)
    client = TestClient(create_app(state))

    def health():
        response = client.get("/operator/health", headers={name: value})
        assert response.status_code == 200
        return response.json()

    def subjects(body):
        found = [a for a in body["alerts"] if a["code"] == "service_health_unconfigured"]
        return {a["subject"] for a in found}

    body = health()
    assert "service_liveness" not in body and body["guardian"] == {"status": "not_configured"}
    assert subjects(body) == {"salad-guardian", "agent-services"}

    secret_path = write(tmp_path / "private-name.json", common(last_loop_at=time.time() - 900))
    configure(state, {**NONE_HERE, "agents": {"path": secret_path, "max_age_seconds": 60}})
    body = health()
    assert subjects(body) == set()
    assert body["service_liveness"]["services"]["agents"]["status"] == "stale"
    assert {
        "code": "agent_host_stale",
        "severity": "critical",
        "subject": "agents",
        "status": "stale",
    } in body["alerts"]
    assert "private-name" not in json.dumps(body)

    configure(state, NONE_HERE)
    codes = {a["code"] for a in health()["alerts"]}
    assert not codes & {*CODES.values(), "service_health_unconfigured"}


def test_status_names_the_subject_and_the_services():
    health = {
        "alerts": [
            {"code": "backup_stale", "severity": "warning"},
            {"code": "approver_stale", "severity": "critical", "subject": "approver"},
        ],
        "service_liveness": {
            "status": "configured",
            "services": {"approver": {"status": "stale"}, "agents": {"status": "not_deployed"}},
        },
    }
    entry = status_cli._health_entry(health)
    assert entry["line"] == (
        "Platform health: backup stale (warning), approver stale for approver (critical)"
    )
    text = status_cli.render_text({"health": entry, "campaigns": []})
    assert "Agent services: approver stale, agents not deployed" in text


@pytest.mark.parametrize("liveness", [None, [], {"status": "config_invalid"}, {"services": {}}])
def test_status_is_unchanged_without_a_services_section(liveness):
    assert "services" not in status_cli._health_entry({"alerts": [], "service_liveness": liveness})
