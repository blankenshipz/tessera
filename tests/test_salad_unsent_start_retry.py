"""ADR 0331: a start the trusted server refused before its provider call is retried, never latched.

Live check (fakes, no network): a start refused before send (e-08,
``preflight_stale_after_ready``) is not latched "started" and not stamped; it is sent again,
bounded, after the group reads stopped and settled again; exhausted retries fail cleanly with
the named window; any other start result is never repeated.

Store (real trusted server, store and HTTP transport double, ``test_salad_server.fixture``): a
second start effect is admitted only when every earlier start is provably unsent (the server's
own ``claim_refused`` record plus the unsent receipt shape); create stays begin-once."""

from __future__ import annotations

import json
import sqlite3
import uuid

import pytest
from test_remote_execution_routing import dispatch
from test_salad_live_check import LocalSession, drive_clocked
from test_salad_server import fixture, preflight, wire

from tessera_control import salad_live_check
from tessera_control.salad_precreate import START_EFFECT_LIMIT, server_refused_start
from tessera_control.salad_server import ProviderReadUnavailable
from tessera_control.salad_unclaimed import prior_starts_unsent, sent_starts
from tessera_control.store import Conflict

WINDOW = "preflight_stale_after_ready"
REFUSED = dict(
    provenance="provider",
    proxy_reason="admission_denied",
    state="unknown",
    provider_id=None,
    allocation_id=None,
    termination_confirmed=False,
    proxy_presend=WINDOW,
    proxy_detail=WINDOW,
    proxy_error_type="ProviderReadUnavailable",
)


# -- live check --------------------------------------------------------------------------------


class RefusedStartSession(LocalSession):
    """Each of the first ``refusals`` starts reads as the trusted server's pre-call refusal (the
    route left ``unknown``); an observe reads the group stopped and settled again unless
    ``settles`` is False. ``sent`` replaces the refusal with another (sent/unknown) result."""

    def __init__(self, refusals, *, settles=True, sent=None):
        super().__init__()
        self.now = 0.0
        self.refusals, self.settles, self.sent = refusals, settles, sent
        self.record["receipts"] = []
        self.record["termination_confirmed"] = True
        self.beats = 0

    def keepalive(self, route):
        self.beats += 1

    def dispatch(self, route, action):
        if action not in {"start", "observe"}:
            return super().dispatch(route, action)
        self.actions.append(action)
        effect = {"id": uuid.uuid4().hex, "action": action}
        self.record["effects"].append(effect)
        if action == "observe":
            if self.settles:
                self.record.update(provider_status="stopped", termination_confirmed=True)
            return self.state(route)
        if self.sent is not None:
            self.record["receipts"].append(dict(self.sent, effect_id=effect["id"]))
            self.record.update(provider_status="unknown", termination_confirmed=False)
        elif self.refusals:
            self.refusals -= 1
            self.record["receipts"].append(dict(REFUSED, effect_id=effect["id"]))
            self.record.update(provider_status="unknown", termination_confirmed=False)
        else:
            self.record["receipts"].append(
                dict(effect_id=effect["id"], provenance="provider", state="stopped",
                     response_status=202, proxy_reason="accepted_pending")
            )  # fmt: skip
            self.record.update(provider_status="stopped", termination_confirmed=True)
        return self.state(route)


def test_a_start_refused_before_send_is_retried_and_latched_only_once_accepted():
    session = RefusedStartSession(2)
    receipt = drive_clocked(session)
    assert receipt["status"] == "passed", receipt
    assert session.actions.count("start") == 3
    assert receipt["start_refused_retries"] == 2
    assert "start_refused_before_call" not in receipt  # the accepted start may have been sent
    assert receipt["prestart_timestamps"]["start"] is not None
    assert receipt["prestart_failure"] is None and receipt["start_preflight_retries"] == 0
    # Between attempts: a beat, and an exact observe reading the group settled again.
    starts = [i for i, a in enumerate(session.actions) if a == "start"]
    assert all("observe" in session.actions[a:b] for a, b in zip(starts, starts[1:], strict=False))
    assert session.beats >= 2


def test_exhausted_unsent_start_retries_fail_named_never_latched_or_stamped(monkeypatch):
    stamped = []
    real = salad_live_check.RunningLatch.note_start
    monkeypatch.setattr(
        salad_live_check.RunningLatch,
        "note_start",
        lambda self: (stamped.append(1), real(self))[1],
    )
    session = RefusedStartSession(99)
    receipt = drive_clocked(session)
    assert receipt["status"] == "inconclusive"
    assert session.actions.count("start") == salad_live_check.START_PREFLIGHT_ATTEMPTS
    assert receipt["start_refused_before_call"] == WINDOW
    assert receipt["start_refused_retries"] == salad_live_check.START_PREFLIGHT_ATTEMPTS - 1
    assert receipt["prestart_timestamps"]["start"] is None
    assert receipt["prestart_failure"]["class"] == "start_failed"
    assert stamped == [] and "running_latch" not in receipt
    assert receipt["cancel_cause"]["class"] == "prestart"
    assert session.cancelled  # falls through to the exact cancel/stop


def test_a_refused_start_whose_group_does_not_settle_again_is_not_resent():
    session = RefusedStartSession(1, settles=False)
    receipt = drive_clocked(session)
    assert receipt["status"] == "inconclusive"
    assert session.actions.count("start") == 1
    # RESTART_SETTLE_READS re-settle observes, then the stop tail's own observes.
    assert session.actions.count("observe") >= 1 + salad_live_check.RESTART_SETTLE_READS
    assert receipt["start_refused_before_call"] == WINDOW
    assert "start_refused_retries" not in receipt
    assert receipt["prestart_timestamps"]["start"] is None and session.cancelled


@pytest.mark.parametrize(
    "sent",
    [
        # Unknown after the provider call: no window at all.
        dict(provenance="provider", proxy_reason="provider_unavailable", state="unknown"),
        # The server's bare refusal with no claim_refused record (no window named).
        dict(provenance="provider", proxy_reason="admission_denied", state="unknown"),
        # A transport window (the request may have been on the wire).
        dict(REFUSED, proxy_presend="connect_failed", proxy_detail="connect_failed"),
        # Any exchange field: a provider exchange happened.
        dict(REFUSED, response_status=503),
        dict(REFUSED, proxy_request_kind="start"),
        dict(REFUSED, proxy_address_family="ipv4"),
    ],
    ids=["unknown_after_send", "bare", "transport", "status", "request_kind", "address"],
)
def test_a_start_that_may_have_been_sent_is_never_repeated(sent):
    session = RefusedStartSession(0, sent=sent)
    receipt = drive_clocked(session)
    assert session.actions.count("start") == 1
    assert receipt["prestart_timestamps"]["start"] is not None  # latched/stamped as today
    assert "start_refused_before_call" not in receipt
    assert "start_refused_retries" not in receipt


def test_the_store_bound_matches_the_live_check_bound():
    assert START_EFFECT_LIMIT == salad_live_check.START_PREFLIGHT_ATTEMPTS


# -- store -------------------------------------------------------------------------------------


def _events(h, event_type):
    with sqlite3.connect(h.store.database_path) as db:
        return [
            json.loads(row[0])
            for row in db.execute(
                "SELECT payload_json FROM events WHERE event_type=? ORDER BY cursor", (event_type,)
            )
        ]


def _created(h):
    wire(h, *preflight(h, absent=True), (201, h.provider_group))
    state = dispatch(h, "create")
    assert state["provider_status"] == "stopped" and state["termination_confirmed"]
    return state


def _stale_after_ready_once(h, monkeypatch):
    """e-08: the post-``ready`` fresh preflight cannot be read once; the server refuses the
    claimed start before its provider call."""
    real = h.server._fresh_after_ready
    calls = []

    def fresh(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise ProviderReadUnavailable("Fresh provider preflight unavailable.")
        return real(*args, **kwargs)

    monkeypatch.setattr(h.server, "_fresh_after_ready", fresh)


def _refused_start(h, monkeypatch):
    _created(h)
    _stale_after_ready_once(h, monkeypatch)
    factory = wire(h, *preflight(h, absent=False))
    state = dispatch(h, "start")
    assert not any(p.endswith("/start") for _, p, _, _ in factory.calls)
    assert server_refused_start(state, state["effects"][-1]) == WINDOW
    (refused,) = _events(h, "salad_proxy.claim_refused")
    assert refused["action"] == "start" and refused["detail"] == WINDOW
    assert state["state"] == "unknown"  # the refusal's receipt leaves the route unresolved
    return state


def _settle(h):
    wire(h, (200, h.provider_group), (200, h.provider_group), (200, {"instances": []}))
    state = dispatch(h, "observe")
    assert state["provider_status"] == "stopped" and state["termination_confirmed"]
    return state


def _proof(h, state):
    with sqlite3.connect(h.store.database_path) as db:
        db.row_factory = sqlite3.Row
        return (
            prior_starts_unsent(db, h.worker["org_id"], state),
            sent_starts(db, h.worker["org_id"], state),
        )


def test_a_second_start_is_admitted_after_a_provably_unsent_start(tmp_path, monkeypatch):
    h = fixture(tmp_path, monkeypatch)
    _refused_start(h, monkeypatch)
    state = _settle(h)
    assert _proof(h, state) == (True, [])
    factory = wire(h, *preflight(h, absent=False), (200, h.provider_group), (202, b""))
    started = dispatch(h, "start")
    assert [p for _, p, _, _ in factory.calls if p.endswith("/start")]
    assert started["receipts"][-1]["response_status"] == 202
    assert [e["action"] for e in started["effects"]].count("start") == 2
    # The accepted start is sent: no third start, and it counts as launched.
    unsent, sent = _proof(h, started)
    assert unsent is False and [e["id"] for e in sent] == [started["effects"][-1]["id"]]
    wire(h, (200, h.provider_group), (200, h.provider_group), (200, {"instances": []}))
    dispatch(h, "observe")
    # A full, fresh preflight so the refusal is the store's begin-once latch, not a read failure.
    factory = wire(h, *preflight(h, absent=False), (200, h.provider_group), (202, b""))
    with pytest.raises(Conflict, match="Effect already attempted"):
        dispatch(h, "start")
    assert not any(p.endswith("/start") for _, p, _, _ in factory.calls)


def test_a_start_refused_before_send_still_needs_a_settled_read_before_restart(
    tmp_path, monkeypatch
):
    h = fixture(tmp_path, monkeypatch)
    _refused_start(h, monkeypatch)
    wire(h, *preflight(h, absent=False), (200, h.provider_group), (202, b""))
    with pytest.raises(Conflict, match="Fresh preflight|stopped-group"):
        dispatch(h, "start")


def _rewrite_route(h, mutate):
    """Rewrite the newest route state as a tampered history would have it."""
    with sqlite3.connect(h.store.database_path) as db:
        cursor, payload = db.execute(
            "SELECT cursor, payload_json FROM events WHERE event_type='remote_execution.state' "
            "ORDER BY cursor DESC LIMIT 1"
        ).fetchone()
        state = json.loads(payload)
        mutate(state)
        db.execute("UPDATE events SET payload_json=? WHERE cursor=?", (json.dumps(state), cursor))


@pytest.mark.parametrize(
    "tamper",
    ["no_record", "exchange_status", "request_kind", "other_window", "record_other_action"],
)
def test_a_second_start_is_refused_unless_the_first_is_provably_unsent(
    tmp_path, monkeypatch, tamper
):
    h = fixture(tmp_path, monkeypatch)
    state = _refused_start(h, monkeypatch)
    start_id = state["effects"][-1]["id"]
    if tamper == "no_record":
        with sqlite3.connect(h.store.database_path) as db:
            db.execute("DELETE FROM events WHERE event_type='salad_proxy.claim_refused'")
    elif tamper == "record_other_action":
        with sqlite3.connect(h.store.database_path) as db:
            db.execute(
                "UPDATE events SET payload_json=json_set(payload_json,'$.action','create') "
                "WHERE event_type='salad_proxy.claim_refused'"
            )
    _settle(h)

    def mutate(route):
        for receipt in route["receipts"]:
            if receipt["effect_id"] != start_id:
                continue
            if tamper == "exchange_status":
                receipt["response_status"] = 503
            elif tamper == "request_kind":
                receipt["proxy_request_kind"] = "start"
            elif tamper == "other_window":
                receipt["proxy_presend"] = receipt["proxy_detail"] = "recheck_refused"

    if tamper in {"exchange_status", "request_kind", "other_window"}:
        _rewrite_route(h, mutate)
    h.route = h.store.get(h.worker, h.route["id"])
    unsent, sent = _proof(h, h.route)
    assert unsent is False and [e["id"] for e in sent] == [start_id]
    wire(h, *preflight(h, absent=False), (200, h.provider_group), (202, b""))
    with pytest.raises(Conflict, match="Effect already attempted"):
        dispatch(h, "start")


def test_the_start_effect_limit_bounds_unsent_restarts():
    state = {"id": "route", "effects": [{"id": str(i), "action": "start"} for i in range(4)]}
    with sqlite3.connect(":memory:") as db:
        assert prior_starts_unsent(db, "org", state) is False  # never queried past the limit


def test_create_is_never_retried_even_after_a_provably_unsent_create(tmp_path, monkeypatch):
    h = fixture(tmp_path, monkeypatch)
    real = h.server._fresh_after_ready
    calls = []

    def fresh(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise ProviderReadUnavailable("Fresh provider preflight unavailable.")
        return real(*args, **kwargs)

    monkeypatch.setattr(h.server, "_fresh_after_ready", fresh)
    wire(h, *preflight(h, absent=True))
    state = dispatch(h, "create")
    assert state["receipts"][-1]["proxy_presend"] == WINDOW
    (refused,) = _events(h, "salad_proxy.claim_refused")
    assert refused["action"] == "create"
    wire(h, *preflight(h, absent=True), (201, h.provider_group))
    with pytest.raises(Conflict, match="Effect already attempted"):
        dispatch(h, "create")
