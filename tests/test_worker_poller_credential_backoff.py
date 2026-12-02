"""Development grant poller: a rejected worker credential backs off instead of looping."""

from __future__ import annotations

import io
import json
import os
from urllib.error import HTTPError

from test_worker_channel import FakeResponse
from test_worker_grant_poller import IMAGE, FakeClock, FakeService, _grant

import tessera_worker.grant_poller as grant_poller_module
from tessera_worker.control_channel import ControlChannelError, HttpControlChannel
from tessera_worker.grant_poller import DevelopmentGrantPoller, GrantPollerConfig
from tessera_worker.service_loop import run_service

REJECTED = "worker_credential_rejected"


def _auth_error(status=401):
    return ControlChannelError("control rejected request", status)


class ScriptedChannel:
    """Answers each get() from a script; an Exception is raised, anything else returned."""

    def __init__(self, *script, grants=()):
        self.script = list(script)
        self.grants = list(grants)
        self.calls = 0

    def get(self, path):
        assert path == "/worker/execution-grants"
        self.calls += 1
        item = self.script.pop(0) if self.script else {"grants": self.grants}
        if isinstance(item, Exception):
            raise item
        return item


def _config(tmp_path, **extra):
    credential = tmp_path / "cred"
    if not credential.exists():
        credential.write_text("worker-token")
        credential.chmod(0o600)
    return GrantPollerConfig(
        "http://127.0.0.1:8765",
        credential,
        tmp_path / "ws",
        tmp_path / "out",
        (IMAGE,),
        **extra,
    )


def _poller(tmp_path, channel, *, fail=None, log=None):
    clock = FakeClock()
    log = [] if log is None else log
    poller = DevelopmentGrantPoller(
        _config(tmp_path),
        channel=channel,
        service_factory=lambda cfg: FakeService(cfg, log, fail),
        sleep=clock.sleep,
        clock=clock,
        jitter=lambda: 0.0,
    )
    return poller, clock, log


def test_listing_401_degrades_skips_calls_within_backoff_then_probes_once(tmp_path):
    channel = ScriptedChannel(*[_auth_error() for _ in range(10)])
    poller, clock, _ = _poller(tmp_path, channel)
    assert poller.degraded_reason() is None
    poller.step()
    assert channel.calls == 1 and poller.degraded_reason() == REJECTED
    for _ in range(3):
        poller.step()
        clock.now += 10
    assert channel.calls == 1
    clock.now = 1000.0 + 60.0
    poller.step()
    assert channel.calls == 2
    # Each repeated refusal doubles the delay up to the cap.
    delays = []
    for _ in range(8):
        delays.append(poller._auth_retry_at - clock.now)
        clock.now = poller._auth_retry_at
        poller.step()
    assert delays == [120.0, 240.0, 480.0, 900.0, 900.0, 900.0, 900.0, 900.0]


def test_successful_probe_clears_degraded_and_the_cycle_lists_grants(tmp_path):
    channel = ScriptedChannel(_auth_error(), grants=[_grant("g1")])
    poller, clock, log = _poller(tmp_path, channel)
    poller.step()
    assert poller.degraded_reason() == REJECTED and log == []
    clock.now += 61
    entries = poller.step()
    # Probe, then the listing: two calls, and the grant ran.
    assert channel.calls == 3 and log == [("g1", IMAGE)]
    assert poller.degraded_reason() is None
    assert [e["grant_id"] for e in entries] == ["g1"]
    assert poller.health()["credential"] == "accepted"


def test_poll_seconds_larger_than_the_minimum_sets_the_first_delay(tmp_path):
    clock = FakeClock()
    channel = ScriptedChannel(_auth_error())
    poller = DevelopmentGrantPoller(
        _config(tmp_path, poll_seconds=200),
        channel=channel,
        service_factory=lambda cfg: FakeService(cfg, []),
        sleep=clock.sleep,
        clock=clock,
        jitter=lambda: 0.0,
    )
    poller.step()
    assert poller._auth_retry_at - clock.now == 200.0


def test_failed_probe_extends_the_backoff_and_makes_no_grant_calls(tmp_path):
    channel = ScriptedChannel(_auth_error(), _auth_error(403))
    poller, clock, log = _poller(tmp_path, channel, log=[])
    poller.step()
    clock.now += 61
    poller.step()
    assert channel.calls == 2 and log == []
    assert poller._auth_retry_at - clock.now == 120.0


def test_grant_run_auth_failure_does_not_count_and_stops_the_cycle(tmp_path):
    # The listing, then the immediate probe after the grant's 401: the probe is refused too.
    listing = {"grants": [_grant("g1"), _grant("g2")]}
    channel = ScriptedChannel(listing, _auth_error(), grants=listing["grants"])
    poller, clock, log = _poller(tmp_path, channel, fail=_auth_error())
    poller.step()
    # Only the first grant was attempted; the cycle stopped and the poller is degraded.
    assert log == [("g1", IMAGE)]
    assert poller._failures.get("g1", 0) == 0
    assert poller.degraded_reason() == REJECTED
    calls = channel.calls
    poller.step()
    assert channel.calls == calls and log == [("g1", IMAGE)]


class GrantRefused:
    """FakeService stand-in: grant g1 is refused with a grant-specific 403; others succeed."""

    def __init__(self, config, log):
        self.config, self.log = config, log

    def run(self):
        self.log.append(self.config.grant_id)
        if self.config.grant_id == "g1":
            raise ControlChannelError("control rejected request", 403)
        return {"state": "collected", "quarantined": True}


def test_grant_specific_403_with_accepted_credential_counts_and_is_given_up(tmp_path):
    # A 403 that refuses the grant (e.g. its snapshot release no longer covers it) while the
    # listing still succeeds is the grant's failure: it counts, the poller is not degraded,
    # the other grant still runs, and after the give-up bound g1 is no longer attempted.
    channel = ScriptedChannel(grants=[_grant("g1"), _grant("g2")])
    clock = FakeClock()
    log = []
    poller = DevelopmentGrantPoller(
        _config(tmp_path),
        channel=channel,
        service_factory=lambda cfg: GrantRefused(cfg, log),
        sleep=clock.sleep,
        clock=clock,
        jitter=lambda: 0.0,
    )
    poller.step()
    assert log == ["g1", "g2"]
    assert poller._failures["g1"] == 1
    assert poller.degraded_reason() is None and poller.credential_rejections == 0
    assert channel.calls == 2  # the listing and one probe
    for _ in range(10):
        poller.step()
    assert log.count("g1") == 5  # the give-up bound, then never again
    assert poller.degraded_reason() is None and poller.credential_rejections == 0


def test_grant_403_with_control_unreachable_on_probe_neither_counts_nor_degrades(tmp_path):
    listing = {"grants": [_grant("g1")]}
    channel = ScriptedChannel(listing, ControlChannelError("control transport unavailable"))
    poller, _, _ = _poller(tmp_path, channel, fail=_auth_error(403))
    poller.step()
    assert poller._failures.get("g1", 0) == 0
    assert poller.degraded_reason() is None and poller.credential_rejections == 0


def test_non_auth_failure_still_counts_toward_the_give_up_bound(tmp_path):
    channel = ScriptedChannel(grants=[_grant("g1")])
    poller, _, _ = _poller(tmp_path, channel, fail=ControlChannelError("bad", 400))
    poller.step()
    assert poller._failures["g1"] == 1 and poller.degraded_reason() is None


def test_authority_gone_403_is_not_a_credential_rejection(tmp_path):
    gone = ControlChannelError("control rejected request", 403, authority_gone=True)
    poller, _, _ = _poller(tmp_path, ScriptedChannel(gone))
    poller.step()
    assert poller.degraded_reason() is None and poller.credential_rejections == 0
    other = tmp_path / "second"
    other.mkdir()
    poller, _, log = _poller(other, ScriptedChannel(grants=[_grant("g1")]), fail=gone)
    poller.step()
    assert log == [("g1", IMAGE)]
    assert poller.degraded_reason() is None and poller.credential_rejections == 0
    assert poller._failures["g1"] == 1


def test_step_logs_one_entry_per_refusal_not_per_skipped_cycle(tmp_path):
    channel = ScriptedChannel(_auth_error(), _auth_error())
    poller, clock, _ = _poller(tmp_path, channel)

    def refusals():
        return [e for e in poller.step() if e.get("action") == REJECTED]

    first = refusals()
    assert len(first) == 1 and first[0]["rejections"] == 1
    assert first[0]["retry_in_seconds"] == 60.0
    assert refusals() == [] and refusals() == []
    clock.now += 61
    second = refusals()
    assert len(second) == 1 and second[0]["rejections"] == 2
    assert "token" not in json.dumps(second)


def test_health_reports_counters_without_secrets(tmp_path):
    channel = ScriptedChannel(_auth_error())
    poller, _, _ = _poller(tmp_path, channel)
    poller.step()
    health = poller.health()
    assert health["credential"] == "rejected" and health["credential_rejections"] == 1
    assert health["credential_retry_in_seconds"] == 60.0
    assert "worker-token" not in json.dumps(health)


def _health(path):
    return json.loads(path.read_text())


def test_run_service_degraded_state_follows_the_callback(tmp_path):
    health = tmp_path / "h.json"
    current = {"reason": REJECTED}
    observed = []

    def step():
        observed.append(_health(health))
        return []

    def degraded():
        reason = current["reason"]
        current["reason"] = None  # recovers after the first health write
        return reason

    run_service(
        step=step,
        interval=0,
        once=False,
        health_file=health,
        name="svc",
        wait=lambda seconds: False,
        max_cycles=2,
        degraded=degraded,
    )
    # The first health write (before step 1) was degraded, the next was running again.
    assert observed[0]["state"] == "degraded" and observed[0]["degraded_reason"] == REJECTED
    assert observed[1]["state"] == "running" and "degraded_reason" not in observed[1]


def test_run_service_raising_degraded_callback_is_degraded_by_class_only(tmp_path):
    health = tmp_path / "h.json"
    observed = []

    def broken():
        raise RuntimeError("secret /path")

    run_service(
        step=lambda: observed.append(_health(health)) or [],
        interval=0,
        once=False,
        health_file=health,
        name="svc",
        wait=lambda seconds: False,
        max_cycles=1,
        degraded=broken,
    )
    assert observed[0]["state"] == "degraded"
    assert observed[0]["degraded_reason"] == "degraded_check_failed:RuntimeError"
    assert "secret" not in health.read_text()


class TokenOpener:
    """Control double: accepts only the token it was told about; records the tokens seen."""

    def __init__(self, accepted):
        self.accepted = accepted
        self.tokens = []

    def __call__(self, request, timeout):
        token = request.get_header("Authorization")
        self.tokens.append(token)
        if token != f"Bearer {self.accepted}":
            raise HTTPError(request.full_url, 401, "no", {}, io.BytesIO(b"{}"))
        return FakeResponse(b'{"grants":[]}')


def test_replaced_credential_file_is_read_and_retried_immediately(tmp_path, monkeypatch):
    opener = TokenOpener("new-token")
    monkeypatch.setattr(
        grant_poller_module,
        "HttpControlChannel",
        lambda url, token, **kw: HttpControlChannel(url, token, opener=opener, **kw),
    )
    config = _config(tmp_path)
    clock = FakeClock()
    poller = DevelopmentGrantPoller(
        config,
        service_factory=lambda cfg: FakeService(cfg, []),
        sleep=clock.sleep,
        clock=clock,
        jitter=lambda: 0.0,
    )
    poller.step()
    assert poller.degraded_reason() == REJECTED and len(opener.tokens) == 1
    poller.step()
    assert len(opener.tokens) == 1  # unchanged file: still backing off

    replacement = tmp_path / "cred.new"
    replacement.write_text("new-token")
    replacement.chmod(0o600)
    os.replace(replacement, config.credential_file)
    poller.step()  # no clock advance: the changed file triggers the retry at once
    assert opener.tokens[1:] == ["Bearer new-token", "Bearer new-token"]
    assert poller.degraded_reason() is None


def test_injected_channel_keeps_its_token_when_the_file_changes(tmp_path):
    channel = ScriptedChannel(_auth_error())
    channel.bearer_token = "injected"
    poller, _, _ = _poller(tmp_path, channel)
    poller.step()
    replacement = tmp_path / "cred.new"
    replacement.write_text("other-token")
    replacement.chmod(0o600)
    os.replace(replacement, tmp_path / "cred")
    poller.step()
    assert channel.calls == 1 and channel.bearer_token == "injected"


def test_unreadable_replacement_keeps_backing_off(tmp_path, monkeypatch):
    opener = TokenOpener("never")
    monkeypatch.setattr(
        grant_poller_module,
        "HttpControlChannel",
        lambda url, token, **kw: HttpControlChannel(url, token, opener=opener, **kw),
    )
    clock = FakeClock()
    poller = DevelopmentGrantPoller(
        _config(tmp_path),
        service_factory=lambda cfg: FakeService(cfg, []),
        sleep=clock.sleep,
        clock=clock,
        jitter=lambda: 0.0,
    )
    poller.step()
    (tmp_path / "cred").chmod(0o644)
    (tmp_path / "cred").write_text("loose-permissions-token")
    poller.step()
    assert len(opener.tokens) == 1 and poller.channel.bearer_token == "worker-token"
