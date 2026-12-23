"""The oneshot that sends new, worsened and cleared health alerts (no real network)."""

from __future__ import annotations

import io
import json
import os
import stat
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tessera_control import alert_delivery as ad

WARN = {"code": "backup_stale", "severity": "warning"}
CRIT = {"code": "approver_stale", "severity": "critical", "subject": "approver"}
URL = "https://hooks.example.test/T0/very-private"


class Opener:
    """Records requests; answers ``status`` or raises it."""

    def __init__(self, status=200):
        self.status, self.sent = status, []

    def open(self, request, timeout):
        if isinstance(self.status, Exception):
            raise self.status
        self.sent.append((request.full_url, json.loads(request.data)))
        reply = io.BytesIO(b"")
        reply.status = self.status
        return reply


class World:
    def __init__(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ALERT_WEBHOOK", URL)
        self.state = tmp_path / "state.json"
        self.config = {"state_file": str(self.state), "webhook_url_env": "ALERT_WEBHOOK"}
        self.opener = Opener()

    def run(self, *alerts, health=None, **kwargs):
        """One run; returns ``(code, summary, events sent)``."""

        def read():
            if isinstance(health, Exception):
                raise health
            return {"alerts": list(alerts)} if health is None else health

        before = len(self.opener.sent)
        code, summary = ad.deliver(
            self.config, read, opener=self.opener,
            now=lambda: datetime(2026, 12, 22, tzinfo=UTC), **kwargs,
        )  # fmt: skip
        sent = self.opener.sent[before:]
        assert len(sent) <= 1
        events = sent[0][1]["events"] if sent else []
        return code, summary, [(e["event"], e["code"], e["subject"]) for e in events]


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def test_the_shipped_unit_can_supply_the_webhook_variable():
    unit = Path(__file__).resolve().parents[1] / "deploy/systemd/tessera-alert-delivery.service"
    lines = unit.read_text().splitlines()
    # Optional (the leading dash), so a host that uses webhook_url_file needs no such file.
    assert "EnvironmentFile=-/etc/tessera/alert-delivery.env" in lines
    assert not [line for line in lines if line.startswith("Environment=")]


def test_new_alerts_are_sent_once_and_cleared_ones_once(world):
    code, _, events = world.run(WARN, CRIT)
    assert code == 0
    assert events == [("firing", "approver_stale", "approver"), ("firing", "backup_stale", "")]
    assert world.run(WARN, CRIT)[2] == []
    assert world.run(WARN)[2] == [("cleared", "approver_stale", "approver")]
    assert world.run(WARN)[2] == []
    assert world.run(WARN, CRIT)[2] == [("firing", "approver_stale", "approver")]


def test_one_code_with_two_subjects_is_two_alerts(world):
    one, two = ({**CRIT, "code": "service_health_unconfigured", "subject": s} for s in "ab")
    assert len(world.run(one, two)[2]) == 2
    assert world.run(two)[2] == [("cleared", "service_health_unconfigured", "a")]


def test_a_rise_is_sent_a_fall_is_not_and_the_next_rise_is(world):
    worse = {**WARN, "severity": "critical"}
    world.run(WARN)
    assert world.run(worse)[2] == [("escalated", "backup_stale", "")]
    event = world.opener.sent[-1][1]["events"][0]
    assert (event["severity"], event["previous_severity"]) == ("critical", "warning")
    assert world.run(WARN)[2] == []
    assert world.run(worse)[2] == [("escalated", "backup_stale", "")]


def test_duplicates_keep_the_worst_severity(world):
    world.run(WARN, {**WARN, "severity": "critical"}, WARN)
    (event,) = world.opener.sent[0][1]["events"]
    assert event["severity"] == "critical"


@pytest.mark.parametrize("failure", [500, 302, OSError(f"cannot reach {URL}")])
def test_a_failed_delivery_keeps_the_state_and_is_repeated_with_one_id(world, failure):
    world.run(WARN)
    saved = world.state.read_bytes()
    world.opener.status = failure
    code, summary, _ = world.run(WARN, CRIT)
    assert code == 1 and summary["status"] == "delivery_failed"
    assert URL not in json.dumps(summary)
    assert world.state.read_bytes() == saved
    world.opener.status = 200
    assert world.run(WARN, CRIT)[2] == [("firing", "approver_stale", "approver")]


def test_the_delivery_id_repeats_for_a_resend_and_differs_for_a_later_same_event():
    events = [{"event": "firing", "subject": "", **WARN}]
    first = ad.message(events, 3, "t1")["delivery_id"]
    assert first == ad.message(events, 3, "t2")["delivery_id"]
    assert first != ad.message(events, 4, "t1")["delivery_id"]


@pytest.mark.parametrize(
    "health",
    [
        ad.HealthUnreadable("URLError"),
        {},
        [],
        {"alerts": "x"},
        {"alerts": [WARN, "x"]},
        {"alerts": [{"code": "Not A Code"}]},
        {"alerts": [WARN] * (ad.MAX_ALERTS + 1)},
    ],
)
def test_unreadable_health_clears_nothing_and_is_itself_an_alert(world, health):
    world.run(WARN, CRIT)
    code, summary, events = world.run(health=health)
    assert code == 1 and summary["status"] == "health_unreadable"
    assert events == [("firing", ad.UNREADABLE, "control")]
    assert world.run(health=health)[2] == []
    assert world.run(WARN, CRIT)[2] == [("cleared", ad.UNREADABLE, "control")]


def test_an_unreadable_offline_file_sends_nothing(world):
    code, _, events = world.run(health=ad.HealthUnreadable("ValueError"), offline=True)
    assert (code, events) == (1, []) and not world.state.exists()


def test_a_dry_run_sends_and_records_nothing(world):
    code, summary, events = world.run(WARN, dry_run=True)
    assert (code, events) == (0, []) and summary["events"] == [["firing", "backup_stale", ""]]
    assert not world.state.exists()


def test_the_state_is_private_and_a_damaged_one_sends_again(world):
    world.run(WARN)
    assert stat.S_IMODE(world.state.stat().st_mode) == 0o600
    for damage in ("{", "[]", '{"schema": "other"}', "[" * 30000):
        world.state.write_text(damage)
        code, summary, events = world.run(WARN)
        assert code == 0 and summary["state_reset"] is True
        assert events == [("firing", "backup_stale", "")]
    assert "state_reset" not in world.run(WARN)[1]


def test_nothing_is_sent_when_the_state_cannot_be_used(world, tmp_path):
    os.symlink(tmp_path / "elsewhere", world.state)
    code, summary, events = world.run(WARN)
    assert (code, summary["status"], events) == (1, "state_unavailable", [])
    world.config["state_file"] = str(tmp_path / "absent" / "state.json")
    assert world.run(WARN)[1]["status"] == "state_unavailable"
    assert world.opener.sent == []


def test_a_second_run_at_the_same_time_stays_out(world):
    with ad._locked(world.state):
        assert world.run(WARN)[1]["status"] == "already_running"


def test_a_command_gets_the_message_and_no_secret_environment(world, tmp_path):
    out = tmp_path / "out.json"
    program = (
        "import json,os,sys;"
        f"json.dump([json.load(sys.stdin), sorted(os.environ)], open({str(out)!r}, 'w'))"
    )
    del world.config["webhook_url_env"]
    world.config["command"] = [sys.executable, "-c", program]
    assert world.run(WARN)[0] == 0
    message, environment = json.loads(out.read_text())
    assert message["schema"] == ad.SCHEMA and "firing: backup_stale (warning)" in message["text"]
    assert "ALERT_WEBHOOK" not in environment
    world.config["command"] = [sys.executable, "-c", "raise SystemExit(3)"]
    assert world.run(CRIT)[1] == {"status": "delivery_failed", "reason": "command_failed"}
    world.config["command"] = [str(tmp_path / "absent")]
    assert world.run(CRIT)[0] == 1


@pytest.mark.parametrize(
    "url",
    [
        "",
        "http://hooks.example.test/x",
        "ftp://h/x",
        "https://u:p@h/x",
        "https:///x",
        "https://h/a b",
    ],
)
def test_unsafe_webhook_urls_are_refused_without_being_named(world, monkeypatch, url):
    monkeypatch.setenv("ALERT_WEBHOOK", url)
    with pytest.raises(ad.ConfigRefused) as refused:
        world.run(WARN)
    assert "example" not in str(refused.value)


def test_plain_http_is_accepted_for_this_host_only():
    for url in ("http://localhost:9/x", "http://127.0.0.1:9/x", "http://[::1]:9/x"):
        assert ad.check_webhook_url(url) == url


def test_a_webhook_file_must_be_private(world, tmp_path):
    path = tmp_path / "url"
    path.write_text(URL + "\n")
    path.chmod(0o600)
    del world.config["webhook_url_env"]
    world.config["webhook_url_file"] = str(path)
    world.run(WARN)
    assert world.opener.sent[0][0] == URL
    path.chmod(0o640)
    with pytest.raises(ad.ConfigRefused):
        world.run(CRIT)


# -- the command line -------------------------------------------------------------------------


@pytest.fixture
def cli(tmp_path, capsys):
    path = tmp_path / "config.json"

    def run(config, *extra):
        if config is not None:
            path.write_text(json.dumps(config))
            path.chmod(0o600)
        code = ad.main(["--config", str(path), *extra])
        captured = capsys.readouterr()
        return code, json.loads(captured.out or captured.err)

    run.path = path
    return run


@pytest.mark.parametrize("config", [None, {}, {"enabled": False, "command": ["/bin/false"]}])
def test_it_is_off_by_default(cli, config):
    assert cli(config) == (0, {"status": "disabled"})


@pytest.mark.parametrize(
    "change",
    [
        {"enabled": "yes"},
        {"webhook_url": URL},  # a secret in the config itself
        {"webhook_url_env": "HOOK"},  # two sinks
        {"command": None},
        {"command": []},
        {"command": "/bin/true"},
        {"command": ["true"]},
        {"state_file": "relative"},
        {"control_url": "https://control.example.test:1"},
        {"owner_header_file": None},
    ],
)
def test_a_bad_config_is_refused(cli, tmp_path, change):
    header = tmp_path / "owner.header"
    header.write_text("Authorization: Bearer x")
    header.chmod(0o600)
    good = {
        "enabled": True,
        "state_file": str(tmp_path / "state.json"),
        "command": ["/bin/true"],
        "owner_header_file": str(header),
    }
    code, body = cli({**good, **change})
    assert code == 2 and body["status"] == "refused" and URL not in json.dumps(body)


def test_a_config_others_can_write_is_refused(cli):
    cli({"enabled": False})
    cli.path.chmod(0o666)
    assert ad.main(["--config", str(cli.path)]) == 2


def test_offline_health_from_a_file_end_to_end(cli, tmp_path):
    health = tmp_path / "health.json"
    health.write_text(json.dumps({"alerts": [CRIT]}))
    config = {
        "enabled": True,
        "state_file": str(tmp_path / "state.json"),
        "command": [sys.executable, "-c", "import sys; sys.stdin.read()"],
    }
    code, body = cli(config, "--health-json", str(health))
    assert code == 0 and body["events"] == [["firing", "approver_stale", "approver"]]
    assert cli(config, "--health-json", str(health))[1]["events"] == []


def test_the_owner_header_goes_to_control_and_errors_name_only_a_class(tmp_path, monkeypatch):
    from tessera_control import agent_research_review as review

    header = tmp_path / "owner.header"
    header.write_text("Authorization: Bearer private-value")
    header.chmod(0o600)
    seen = []

    class Control:
        def open(self, request, timeout):
            seen.append((request.full_url, request.get_header("Authorization")))
            if len(seen) > 1:
                raise OSError("private-value")
            return io.BytesIO(json.dumps({"alerts": [WARN]}).encode())

    monkeypatch.setattr(review.urllib.request, "build_opener", lambda *_: Control())
    assert ad.fetch_health("http://localhost:8765", header) == {"alerts": [WARN]}
    assert seen == [("http://localhost:8765/operator/health", "Bearer private-value")]
    with pytest.raises(ad.HealthUnreadable) as failed:
        ad.fetch_health("http://localhost:8765", header)
    assert str(failed.value) == "OSError"
