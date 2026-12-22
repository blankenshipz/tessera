"""The live check spaces out its provider observes while a route is read running (bounded
setting, default 30 s) and keeps every other part of a pass on the normal interval: the
guardian heartbeat, the cancel check and the guardian evidence read. The guardian, not this
driver, decides stops, retention and billing, so no wall-clock window, completion or stop moves.

Isolated orchestration (fake sessions, a fake clock). Never provider evidence; no network.
"""

import inspect
import json

import pytest
from test_salad_live_check_running_cancel import DeployingSession, RunningSession

from tessera_control import salad_live_check as live
from tessera_control.salad_live_check import (
    POLL_INTERVAL_CAP_SECONDS,
    PRESTART_POLL_INTERVAL_SECONDS,
    RUNNING_OBSERVE_INTERVAL_BOUNDS,
    RUNNING_OBSERVE_INTERVAL_SECONDS,
    RUNNING_OBSERVE_KEY,
    SHARED_BUDGET_KEY,
    _drive,
    _guardian_stop_signal,
    _reusable_running,
    running_observe_interval,
)

# Provider GETs one observe costs: the preflight group read, then the instance read's group
# read and instance list read.
GETS_PER_OBSERVE = 3


class TimedSession(RunningSession):
    """A running route whose guardian facts change at fake-clock times, not observe counts."""

    def __init__(self, *, retain_at=None, signal_at=None, stopped_at=None, **kwargs):
        super().__init__(**kwargs)
        self.retain_at = retain_at
        self.signal_at = signal_at
        self.stopped_at = stopped_at
        self.observe_times = []
        self.evidence_times = []
        self.beat_times = []
        self.evidence_errors = {}
        self.cancelled_at = None

    def dispatch(self, route, action):
        loop = action == "observe" and "start" in self.actions and not self.cancelled
        if loop:
            self.observe_times.append(self.now)
        state = super().dispatch(route, action)
        if loop and self.stopped_at is not None and self.now >= self.stopped_at:
            return dict(state, provider_status="stopped")
        return state

    def keepalive(self, route):
        if "start" in self.actions and not self.cancelled:
            self.beat_times.append(self.now)
        super().keepalive(route)

    def evidence(self, route):
        if "start" in self.actions and not self.cancelled:
            self.evidence_times.append(self.now)
            error = self.evidence_errors.pop(self.now, None)
            if error is not None:
                raise error
        if self.retain_at is not None and self.now >= self.retain_at:
            self.proof.update(output_retained=True, stop_confirmed=True)
        if self.signal_at is not None and self.now >= self.signal_at:
            self.proof["guardian_group_stopped"] = True
        return self.proof

    def cancel(self, route):
        if self.cancelled_at is None:
            self.cancelled_at = self.now
        super().cancel(route)


def drive(session, *, running_observe_seconds, max_polls=120, max_seconds=600):
    def sleep(seconds):
        session.now += seconds

    return _drive(
        session,
        route_id="exact-route",
        source_revision="a" * 40,
        max_seconds=max_seconds,
        max_polls=max_polls,
        sleep=sleep,
        clock=lambda: session.now,
        running_observe_seconds=running_observe_seconds,
    )


def gaps(times):
    return [b - a for a, b in zip(times, times[1:], strict=False)]


def test_running_interval_default_and_bounds():
    assert RUNNING_OBSERVE_INTERVAL_SECONDS == 30
    assert RUNNING_OBSERVE_INTERVAL_BOUNDS == (5, 60)
    assert running_observe_interval() == 30
    assert running_observe_interval(None) == 30
    assert running_observe_interval(5) == 5
    assert running_observe_interval(60) == 60
    for bad in (4, 61, 0, -30, 30.0, "30", True):
        with pytest.raises(ValueError, match="bounded running observe interval"):
            running_observe_interval(bad)
    with pytest.raises(ValueError, match="bounded running observe interval"):
        drive(TimedSession(), running_observe_seconds=61)


def test_run_passes_the_bounded_setting_and_the_config_key_is_optional():
    # ``run`` is the only production caller of the seam: it resolves the optional config key
    # through the bounded reader, so an absent key means the default, never "every pass".
    source = inspect.getsource(live.run)
    assert "running_observe_interval(session.config.get(RUNNING_OBSERVE_KEY))" in source
    assert RUNNING_OBSERVE_KEY == "running_observe_interval_seconds"
    loader = inspect.getsource(live)
    # The exact closed set of optional keys (whitespace aside: the expression spans lines).
    assert (
        "or set(value) - {WATCH_SIGNALS_KEY, ROUTE_WINDOW_KEY, RUNNING_OBSERVE_KEY, "
        "SHARED_BUDGET_KEY} != keys or value["
    ) in " ".join(loader.split())
    assert "running_observe_interval(value[RUNNING_OBSERVE_KEY])" in loader


def test_the_shared_budget_key_is_optional_and_only_ever_true(tmp_path, monkeypatch):
    from test_salad_live_check import concrete_session

    session, _h, path = concrete_session(tmp_path, monkeypatch)
    session.close()
    document = json.loads(path.read_text())
    assert SHARED_BUDGET_KEY == "shared_request_budget"
    assert SHARED_BUDGET_KEY not in document
    assert SHARED_BUDGET_KEY not in live._config(path)[0]

    def rewrite(extra):
        path.write_text(json.dumps(document | extra))
        path.chmod(0o600)

    rewrite({SHARED_BUDGET_KEY: True})
    assert live._config(path)[0][SHARED_BUDGET_KEY] is True
    for bad in (False, None, 1, 0, "true", {}):
        rewrite({SHARED_BUDGET_KEY: bad})
        with pytest.raises(ValueError, match="shared request budget flag must be true or absent"):
            live._config(path)
    rewrite({SHARED_BUDGET_KEY: True, "other": 1})
    with pytest.raises(ValueError, match="closed server config"):
        live._config(path)


def test_prestart_interval_unchanged():
    assert PRESTART_POLL_INTERVAL_SECONDS == 30
    assert POLL_INTERVAL_CAP_SECONDS == 10

    def deploying(setting):
        session = DeployingSession()
        times = []
        plain = session.dispatch

        def dispatch(route, action):
            if action == "observe" and "start" in session.actions and not session.cancelled:
                times.append(session.now)
            return plain(route, action)

        session.dispatch = dispatch
        receipt = drive(session, running_observe_seconds=setting, max_polls=60, max_seconds=300)
        return times, session.keepalives, receipt["reason"]

    every_pass, slow = deploying(None), deploying(RUNNING_OBSERVE_INTERVAL_SECONDS)
    assert slow == every_pass
    assert len(every_pass[0]) > 2
    assert set(gaps(every_pass[0])) == {PRESTART_POLL_INTERVAL_SECONDS}


@pytest.mark.parametrize(("max_seconds", "max_polls"), [(600, 120), (300, 30), (7200, 720)])
def test_wall_clock_windows_preserved(max_seconds, max_polls):
    def window(setting):
        session = TimedSession()
        receipt = drive(
            session, running_observe_seconds=setting, max_polls=max_polls, max_seconds=max_seconds
        )
        return session, receipt

    before, before_receipt = window(None)
    after, after_receipt = window(RUNNING_OBSERVE_INTERVAL_SECONDS)
    # The same passes at the same times: heartbeats, evidence reads, the deadline stop.
    assert after.beat_times == before.beat_times
    assert after.evidence_times == before.evidence_times
    assert after.cancelled_at == before.cancelled_at == max_seconds
    assert after_receipt["reason"] == before_receipt["reason"]
    assert after_receipt["cancel_cause"] == before_receipt["cancel_cause"]
    assert after_receipt["cancel_cause"]["class"] == "deadline"
    interval = min(POLL_INTERVAL_CAP_SECONDS, max(1, max_seconds / max_polls))
    assert set(gaps(after.beat_times)) == {interval}
    assert len(after.observe_times) < len(before.observe_times) == len(before.beat_times)


def test_request_count_per_minute_per_route_at_the_default():
    session = TimedSession()
    drive(session, running_observe_seconds=RUNNING_OBSERVE_INTERVAL_SECONDS)
    assert min(gaps(session.observe_times)) >= RUNNING_OBSERVE_INTERVAL_SECONDS
    assert set(gaps(session.beat_times)) == {5}  # the guardian heartbeat stays at 5 s
    for start in range(0, 540, 5):
        minute = [t for t in session.observe_times if start <= t < start + 60]
        assert len(minute) * GETS_PER_OBSERVE <= 6
    legacy = TimedSession()
    drive(legacy, running_observe_seconds=None)
    minute = [t for t in legacy.observe_times if 60 <= t < 120]
    assert len(minute) * GETS_PER_OBSERVE == 36


def test_lower_bound_is_the_every_pass_cadence():
    session, legacy = TimedSession(), TimedSession()
    receipt = drive(session, running_observe_seconds=5)
    drive(legacy, running_observe_seconds=None)
    assert session.observe_times == legacy.observe_times
    assert "running_observes_reused" not in receipt


def test_no_redundant_read_when_skipped_is_safe():
    session = TimedSession()
    receipt = drive(session, running_observe_seconds=RUNNING_OBSERVE_INTERVAL_SECONDS)
    passes = len(session.beat_times)
    assert receipt["running_observes_reused"] == passes - len(session.observe_times)
    assert receipt["running_observes_reused"] >= passes * 4 // 6
    assert receipt["last_provider_status"] in {"running", "stopped"}
    assert receipt["observe_transient_failures"] == 0


def test_reuse_needs_an_affirmative_running_read_without_move_or_stop():
    running = {"provider_status": "running"}
    assert _reusable_running(running)
    assert not _reusable_running(dict(running, reallocated=True))
    assert not _reusable_running(dict(running, desired="stop"))
    for status in ("stopped", "unknown", "pending", "deploying", "failed", "deleted", None):
        assert not _reusable_running({"provider_status": status})
    # A durable route whose latest readback was not a successful exact read is never reused.
    failed = dict(running, receipts=[{"proxy_reason": None}])
    assert not _reusable_running(failed)
    assert _reusable_running(dict(running, receipts=[{"proxy_reason": "observed"}]))
    assert not _reusable_running(None)


def test_guardian_stop_signals():
    assert not _guardian_stop_signal({"output_retained": False, "stop_cause": None})
    for key, value in (
        ("stop_cause", "deadline"),
        ("guardian_group_stopped", True),
        ("provider_stop_confirmed", True),
        ("stop_confirmed", True),
        ("output_retained", True),
    ):
        assert _guardian_stop_signal({key: value})
    assert _guardian_stop_signal(
        {"custody_work_begun": False, "stop_cause": live.NONZERO_EXIT_CAUSE}
    )
    assert _guardian_stop_signal(None)  # unreadable evidence never permits a reuse


def test_fast_path_completion_is_not_delayed():
    # The guardian retains the output between two observes: the evidence read of the next
    # pass ends the run at the same time as with an observe on every pass.
    def completed(setting):
        session = TimedSession(retain_at=47)
        receipt = drive(session, running_observe_seconds=setting)
        return session.evidence_times[-1], receipt["reason"], session.cancelled

    assert completed(RUNNING_OBSERVE_INTERVAL_SECONDS) == completed(None)
    assert completed(RUNNING_OBSERVE_INTERVAL_SECONDS)[0] == 50


def test_fast_path_guardian_stop_signal_observes_on_the_next_pass():
    session = TimedSession(signal_at=42)
    drive(
        session,
        running_observe_seconds=RUNNING_OBSERVE_INTERVAL_SECONDS,
        max_polls=24,
        max_seconds=120,
    )
    # Seen by the evidence read at 45 s; from the next pass on every pass observes afresh.
    assert [t for t in session.observe_times if t <= 45] == [0, 30]
    assert [t for t in session.observe_times if t > 45] == [t for t in session.beat_times if t > 45]


def test_provider_stop_without_a_guardian_signal_is_seen_within_the_interval():
    session = TimedSession(stopped_at=31)
    drive(
        session,
        running_observe_seconds=RUNNING_OBSERVE_INTERVAL_SECONDS,
        max_polls=24,
        max_seconds=120,
    )
    first = min(t for t in session.observe_times if t >= 31)
    assert first - 31 <= RUNNING_OBSERVE_INTERVAL_SECONDS - 1
    # A state that is not running is never reused: every later pass observes.
    assert [t for t in session.observe_times if t >= first] == [
        t for t in session.beat_times if t >= first
    ]


def test_failed_observe_is_retried_on_the_next_pass():
    def retries(setting):
        session = TimedSession(observe_errors=[None, TimeoutError("read"), TimeoutError("read")])
        receipt = drive(session, running_observe_seconds=setting, max_polls=24, max_seconds=120)
        return session, receipt

    session, receipt = retries(RUNNING_OBSERVE_INTERVAL_SECONDS)
    legacy, legacy_receipt = retries(None)
    # The observe due at 30 s fails twice: tried again at 35 and 40, then spaced out again.
    assert session.observe_times[:5] == [0, 30, 35, 40, 70]
    assert receipt["observe_transient_failures"] == 2
    assert legacy_receipt["observe_transient_failures"] == 2
    assert session.beat_times == legacy.beat_times


def test_failed_evidence_read_forces_a_fresh_observe():
    session = TimedSession()
    session.evidence_errors[10.0] = TimeoutError("guardian status")
    drive(
        session,
        running_observe_seconds=RUNNING_OBSERVE_INTERVAL_SECONDS,
        max_polls=24,
        max_seconds=120,
    )
    # No guardian answer at 10 s means no fast path: the next pass observes the provider.
    assert session.observe_times[:3] == [0, 15, 45]


def test_executor_setting_has_the_same_default_and_bounds():
    from annotated_types import Ge, Le

    from tessera_control import campaign_salad_executor as executor

    field = executor.ExecutorConfig.model_fields["running_observe_interval_seconds"]
    assert field.default == RUNNING_OBSERVE_INTERVAL_SECONDS
    bounds = {type(m): m for m in field.metadata}
    assert (bounds[Ge].ge, bounds[Le].le) == RUNNING_OBSERVE_INTERVAL_BOUNDS
    # Written to the live config only when set away from the default.
    writer = inspect.getsource(executor)
    assert "if self.config.running_observe_interval_seconds != 30:" in writer
    assert f'config["{RUNNING_OBSERVE_KEY}"]' in writer
