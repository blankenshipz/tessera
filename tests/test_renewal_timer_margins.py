"""Every shipped renewal timer leaves room for a failed attempt before the credential expires."""

from __future__ import annotations

import configparser
import importlib.util
import re
import shlex
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tessera_control import agent_talk_cli
from tessera_control import executor_enrollment as ee

ROOT = Path(__file__).resolve().parents[1]
TIMERS = sorted((ROOT / "deploy").glob("*/tessera-*renew*.timer"))
ACCURACY = 1  # minutes: systemd may also run a timer this late (AccuracySec=, default 1min)
UNITS = {"min": 1, "h": 60}


def parse(path):
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str
    parser.read(path, encoding="utf-8")
    return parser


def minutes(span):
    number, unit = re.fullmatch(r"(\d+)(min|h)", span).groups()
    return int(number) * UNITS[unit]


def lateness(timer):
    return minutes(timer.get("RandomizedDelaySec", "0min")) + ACCURACY


def longest_gap(timer, periods=1):
    """The longest time in minutes over which only ``periods`` runs are due: the earlier run
    had no random delay and the last one all of it."""
    assert "AccuracySec" not in timer
    if "OnUnitActiveSec" in timer:
        return periods * (minutes(timer["OnUnitActiveSec"]) + lateness(timer))
    hours, minute = re.fullmatch(r"\*-\*-\* ([\d,/]+):(\d\d):00 UTC", timer["OnCalendar"]).groups()
    if "/" in hours:
        first, step = map(int, hours.split("/"))
        at = list(range(first, 24, step))
    else:
        at = [int(hour) for hour in hours.split(",")]
    runs = [(24 * day + hour) * 60 + int(minute) for day in range(periods + 1) for hour in at]
    return max(b - a for a, b in zip(runs, runs[periods:], strict=False)) + lateness(timer)


def service_of(path):
    timer = parse(path)
    name = timer["Timer"].get("Unit", path.with_suffix(".service").name)
    service = parse(path.with_name(name))["Service"]
    return service, shlex.split(service["ExecStart"].replace("\\\n", " "))


def renewed_lifetime(path):
    """Minutes that one run of the shipped service adds, from the code or command it runs."""
    _, words = service_of(path)
    if any(word.endswith("scripts/executor_enrollment.py") for word in words):
        return ee.RENEW_STEP / timedelta(minutes=1)
    assert words[words.index("-m") + 1] == "tessera_control.cli"
    sent = {}

    def transport(method, route, body, key):
        if method == "POST":
            sent.update(body)
            return 200, body
        if route.startswith("/credentials?"):
            row = {"principal_id": "p", "kind": "agent", "revoked_at": None, "credential_id": "c"}
            return 200, {"credentials": [row]}
        return 200, {"bound_host_principal_id": "p"}

    hours = float(words[words.index("--hours") + 1])
    before = datetime.now(UTC)
    arguments = type("Arguments", (), {"hours": hours, "agent": "a"})
    assert agent_talk_cli._renew_host(arguments, transport, "", "a", "k", lambda _: None) == 0
    return round((datetime.fromisoformat(sent["expires_at"]) - before) / timedelta(minutes=1))


def enrollment_default():
    """Minutes an agent credential lasts when the owner names no duration."""
    source = ROOT / "scripts" / "enroll_local_mcp.py"
    spec = importlib.util.spec_from_file_location("enroll_local_mcp_margins", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    seen = []
    module.enroll = lambda args, *rest, **options: seen.append(args.duration_minutes) or {}
    required = ["--owner-header", "h", "--private-dir", "d", "--project-id", "p"]
    module.main([*required, "--destination", "connector.local"])
    return seen[0]


def test_every_kind_of_renewed_credential_has_a_timer():
    assert {path.name for path in TIMERS} == {
        "tessera-cpu-worker-renew.timer",
        "tessera-executor-renew.timer",
        "tessera-renew-agents.timer",
        "tessera-renew-connector.timer",
    }


@pytest.mark.parametrize("path", TIMERS, ids=lambda p: p.name)
def test_one_failed_renewal_does_not_let_the_credential_lapse(path):
    timer, lifetime = parse(path)["Timer"], renewed_lifetime(path)
    assert longest_gap(timer) <= lifetime / 2  # the next run comes with half the lifetime left
    assert lifetime - longest_gap(timer, 2) >= 6 * 60  # after a failed run, hours, not minutes


@pytest.mark.parametrize("schedule", ["*-*-* 01,13:30:00 UTC", "*-*-* 01:30:00 UTC"])
def test_a_slower_schedule_would_let_it_lapse_after_one_failure(schedule):
    timer = {"OnCalendar": schedule, "RandomizedDelaySec": "5min"}
    assert longest_gap(timer, 2) > ee.RENEW_STEP / timedelta(minutes=1)


@pytest.mark.parametrize("path", TIMERS, ids=lambda p: p.name)
def test_the_first_renewal_comes_before_the_issued_credential_expires(path):
    timer = parse(path)["Timer"]
    if "executor_enrollment.py" in parse(path.with_suffix(".service"))["Service"]["ExecStart"]:
        # enroll() issues for RENEW_STEP, and the timer may have to wait a full interval.
        assert longest_gap(timer, 2) < ee.RENEW_STEP / timedelta(minutes=1)
        return
    # systemd starts the unit at once when OnBootSec= is already past as the timer starts.
    start = timer.get("OnActiveSec") or timer["OnBootSec"]
    assert minutes(start) + lateness(timer) <= enrollment_default() / 2


@pytest.mark.parametrize("path", TIMERS, ids=lambda p: p.name)
def test_the_timer_starts_a_shipped_one_shot_service(path):
    service, words = service_of(path)
    assert service["Type"] == "oneshot"
    assert "renew" in words or "renew-host" in words
    assert parse(path)["Install"]["WantedBy"] == "timers.target"
