"""ADR 0330: slow control writes no longer lose a create at the use-time recheck.

The smoke of 2026-12-15: just after a restart, with several routes starting, control writes
took up to 4.6 s. The preflight a create was claimed with was then older than its 5 s use-time
bound at the recheck that follows the claim, and the create was refused before any POST as
``recheck_refused``. The server now reads the preflight again once (reads only) and rechecks;
anything else still refuses, and never more than one POST is sent. Fake provider only.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from test_remote_execution_routing import dispatch
from test_salad_server import fixture, preflight, wire

from tessera_control import remote_execution_salad, salad_http
from tessera_control.campaign_salad_executor import live_check_stderr_class
from tessera_control.salad_server import RECHECK_CAUSES, STALE_RECHECK_ACTIONS
from tessera_control.store import Conflict

LOGGER = "tessera_control.salad_server"
SLOW_WRITE_SECONDS = 6


def _events(h, event_type):
    with sqlite3.connect(h.store.database_path) as db:
        return [
            json.loads(row[0])
            for row in db.execute(
                "SELECT payload_json FROM events WHERE event_type=? ORDER BY cursor", (event_type,)
            )
        ]


def _world(h, monkeypatch, *, slow=True, refuse_recheck=()):
    """The freshness clock jumps 6 s while the claim is written (no sleeping), as a slow control
    write does; a preflight read made afterwards is stamped on the shifted clock. Returns what
    was sent, the preflights read, the rechecks made and the guardian reports."""
    shift = dict(seconds=0)
    real = remote_execution_salad.datetime

    class Shifted(real):
        @classmethod
        def now(cls, tz=None):
            return real.now(tz) + timedelta(seconds=shift["seconds"])

    monkeypatch.setattr(remote_execution_salad, "datetime", Shifted)
    inside = dict(on=False)
    monkeypatch.setattr(
        salad_http,
        "utc_now",
        lambda: (
            (datetime.now(UTC) + timedelta(seconds=shift["seconds"] if inside["on"] else 0))
            .isoformat()
            .replace("+00:00", "Z")
        ),
    )
    sent, reads, rechecks, reported = [], [], [], []
    send, read = h.server.transport.send, h.server.transport.preflight

    def counted_send(*args, **kwargs):
        sent.append(args[0])
        return send(*args, **kwargs)

    def counted_read(*args, **kwargs):
        inside["on"] = True
        try:
            result = read(*args, **kwargs)
        finally:
            inside["on"] = False
        reads.append(result)
        return result

    monkeypatch.setattr(h.server.transport, "send", counted_send)
    monkeypatch.setattr(h.server.transport, "preflight", counted_read)
    claim = h.server.store.claim_proxy

    def slow_claim(*args, recheck=False, **kwargs):
        if recheck:
            rechecks.append(len(reads))
            if len(rechecks) in refuse_recheck:
                raise Conflict("Remote execution lease/epoch is fenced.")
        state = claim(*args, recheck=recheck, **kwargs)
        if not recheck and slow:
            shift["seconds"] += SLOW_WRITE_SECONDS  # the claim's own commit was slow
        return state

    monkeypatch.setattr(h.server.store, "claim_proxy", slow_claim)

    def call(body, cap=16384):
        reported.append(body)
        return dict(status="reserved")

    monkeypatch.setattr(h.server.safety, "_call", call)
    return sent, reads, rechecks, reported


def _posts(factory):
    return [1 for m, p, _, _ in factory.calls if m == "POST" and p.endswith("/containers")]


def _refusal_lines(caplog):
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == LOGGER and "refused before the provider call" in r.getMessage()
    ]


def test_a_slow_claim_write_re_reads_the_preflight_and_the_create_is_sent_once(
    tmp_path, monkeypatch, caplog
):
    caplog.set_level(logging.WARNING, logger=LOGGER)
    h = fixture(tmp_path, monkeypatch)
    sent, reads, rechecks, reported = _world(h, monkeypatch)
    # The dispatcher's preflight, the re-read after the stale recheck, then the create's 201.
    factory = wire(
        h, *preflight(h, absent=True), *preflight(h, absent=True), (201, h.provider_group)
    )
    state = dispatch(h, "create")
    assert sent == ["create_stopped"] and len(_posts(factory)) == 1
    assert len(reads) == 2 and all(r.status == "observed" for r in reads)
    # Stale recheck, the recheck with the fresh preflight, then the post-ready recheck.
    assert rechecks == [1, 2, 2]
    assert state["receipts"][-1]["proxy_reason"] != "admission_denied"
    assert state["provider_id"] is not None
    assert _events(h, "salad_proxy.claim_refused") == []
    assert [b for b in reported if b["operation"] == "create_rejected"] == []
    assert _refusal_lines(caplog) == []
    assert any("preflight_reread=recovered" in r.getMessage() for r in caplog.records)


def test_without_a_slow_write_nothing_is_read_twice(tmp_path, monkeypatch):
    h = fixture(tmp_path, monkeypatch)
    sent, reads, rechecks, _ = _world(h, monkeypatch, slow=False)
    wire(h, *preflight(h, absent=True), (201, h.provider_group))
    dispatch(h, "create")
    assert sent == ["create_stopped"] and len(reads) == 1 and rechecks == [1, 1]


def _assert_refused(h, state, factory, sent, reported, caplog, cause):
    assert sent == [] and _posts(factory) == []
    receipt = state["receipts"][-1]
    assert receipt["proxy_reason"] == "admission_denied"
    assert receipt["proxy_presend"] == "recheck_refused"
    (refused,) = _events(h, "salad_proxy.claim_refused")
    assert refused["detail"] == "recheck_refused" and refused["action"] == "create"
    assert len([b for b in reported if b["operation"] == "create_rejected"]) == 1
    (line,) = _refusal_lines(caplog)
    assert line.endswith(f"detail=recheck_refused error_type=Conflict cause={cause}")
    assert cause in RECHECK_CAUSES
    # The executor's journal names it as one closed token.
    token = f"refused_before_call.create_stopped.recheck_refused.{cause}"
    assert live_check_stderr_class(line.encode() + b"\n") == token


def test_a_failed_re_read_still_refuses_before_any_post(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=LOGGER)
    h = fixture(tmp_path, monkeypatch)
    sent, reads, rechecks, reported = _world(h, monkeypatch)
    factory = wire(h, *preflight(h, absent=True), (500, {}))
    state = dispatch(h, "create")
    assert rechecks == [1]  # no second recheck without a fresh preflight
    _assert_refused(h, state, factory, sent, reported, caplog, "preflight_stale")


def test_a_refusal_that_is_not_staleness_is_never_re_read(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=LOGGER)
    h = fixture(tmp_path, monkeypatch)
    sent, reads, rechecks, reported = _world(h, monkeypatch, slow=False, refuse_recheck={1})
    factory = wire(h, *preflight(h, absent=True))
    state = dispatch(h, "create")
    assert len(reads) == 1 and rechecks == [1]
    _assert_refused(h, state, factory, sent, reported, caplog, "claim_conflict")


def test_a_recheck_that_refuses_the_fresh_preflight_too_is_final(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=LOGGER)
    h = fixture(tmp_path, monkeypatch)
    # Stale at the first recheck, and the recheck with the fresh preflight is refused as well
    # (for example the lease was fenced meanwhile): one re-read, never a second, no POST.
    sent, reads, rechecks, reported = _world(h, monkeypatch, refuse_recheck={2})
    factory = wire(h, *preflight(h, absent=True), *preflight(h, absent=True))
    state = dispatch(h, "create")
    assert len(reads) == 2 and rechecks == [1, 2]
    _assert_refused(h, state, factory, sent, reported, caplog, "claim_conflict_after_reread")


def _recheck(h, monkeypatch, operation, *, reread, refusals=(True,), stale=True):
    server = h.server
    calls = dict(rechecks=0, rereads=[])
    pending = list(refusals)

    def claim_recheck(request, preflight_):
        calls["rechecks"] += 1
        if pending and pending.pop(0):
            raise Conflict("Fresh exact Salad target preflight required.")
        return {"rechecked_with": preflight_}

    def reread_preflight(action, state, secret):
        calls["rereads"].append(action)
        return {"fresh": True}

    monkeypatch.setattr(server, "_claim_recheck", claim_recheck)
    monkeypatch.setattr(server, "_reread_preflight", reread_preflight)
    monkeypatch.setattr(server.store, "get", lambda worker, route: {"provider_id": "group-1"})
    monkeypatch.setattr(
        "tessera_control.salad_server.preflight_refusal",
        lambda preflight_, action, provider_id: "preflight_stale" if stale else None,
    )
    request = type("R", (), dict(operation=operation, route_id="r", effect_id="e"))()
    return server._recheck_claim(request, {"old": True}, object(), reread=reread), calls


@pytest.mark.parametrize("operation", ["create_stopped", "start", "stop"])
def test_create_start_and_stop_re_read_once(tmp_path, monkeypatch, operation):
    h = fixture(tmp_path, monkeypatch)
    (state, fresh), calls = _recheck(h, monkeypatch, operation, reread=True)
    assert fresh == {"fresh": True} and state == {"rechecked_with": fresh}
    assert calls["rechecks"] == 2 and len(calls["rereads"]) == 1
    assert set(calls["rereads"]) <= STALE_RECHECK_ACTIONS


@pytest.mark.parametrize("operation", ["read_group", "read_instance", "delete"])
def test_reads_and_deletes_are_refused_as_before(tmp_path, monkeypatch, operation):
    h = fixture(tmp_path, monkeypatch)
    with pytest.raises(Conflict) as refused:
        _recheck(h, monkeypatch, operation, reread=True)
    assert refused.value.recheck_cause == "preflight_stale"


def test_after_ready_a_create_is_never_re_read_again(tmp_path, monkeypatch):
    # The guardian's post-ready allowance already holds one re-read (ADR 0235): the second
    # recheck of a create or start passes ``reread=False``.
    h = fixture(tmp_path, monkeypatch)
    with pytest.raises(Conflict) as refused:
        _recheck(h, monkeypatch, "create_stopped", reread=False)
    assert refused.value.recheck_cause == "preflight_stale"


def test_a_fresh_preflight_names_the_refusal_a_claim_conflict(tmp_path, monkeypatch):
    h = fixture(tmp_path, monkeypatch)
    with pytest.raises(Conflict) as refused:
        _recheck(h, monkeypatch, "create_stopped", reread=True, stale=False)
    assert refused.value.recheck_cause == "claim_conflict"
