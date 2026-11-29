"""ADR 0235: every failure between the claim and the provider call is recorded refused and unsent.

Six windows (first credential check, recheck 1, credential check after it, the guardian's
``ready``, recheck 2, credential check after it) each carry their own closed token. A failure
injected into each, on the real trusted server, store and HTTP transport double, must send
nothing, record ``salad_proxy.claim_refused`` with the window's detail, report a create unsent to
the guardian with that detail (never a bare summary), return ``admission_denied`` naming the
token and the exception's type, and log the token and type but never the exception's text. A
failure inside ``transport.send`` is a different thing: nothing is recorded refused."""

from __future__ import annotations

import json
import logging
import sqlite3

import pytest
from test_remote_execution_routing import dispatch
from test_salad_server import fixture, preflight, wire

from tessera_control.salad_unclaimed import create_claimed

SECRET_TEXT = "injected-failure-text-with-10.1.2.3-and-/private/path"


class InjectedFault(RuntimeError):
    pass


def _events(h, event_type):
    with sqlite3.connect(h.store.database_path) as db:
        return [
            json.loads(row[0])
            for row in db.execute(
                "SELECT payload_json FROM events WHERE event_type=? ORDER BY cursor", (event_type,)
            )
        ]


def _claimed(h, operation_id):
    with sqlite3.connect(h.store.database_path) as db:
        db.row_factory = sqlite3.Row
        return create_claimed(db, h.worker["org_id"], operation_id)


def _guardian(h, monkeypatch):
    """A guardian fake that records every ``create_rejected`` report."""
    reported = []

    def call(body, cap=16384):
        reported.append(body)
        return dict(status="reserved")

    monkeypatch.setattr(h.server.safety, "_call", call)
    return reported


def _count_send(h, monkeypatch, *, fail=None):
    sent = []
    real = h.server.transport.send

    def send(*args, **kwargs):
        sent.append(args[0])
        if fail is not None:
            raise fail
        return real(*args, **kwargs)

    monkeypatch.setattr(h.server.transport, "send", send)
    return sent


def _inject(h, monkeypatch, window):
    """Raise ``InjectedFault`` at ``window``; the counters restart at each request's first claim."""
    fault = InjectedFault(SECRET_TEXT)
    seen = dict(credential=0, recheck=0, armed=False)
    store_type = h.store
    claim = store_type.claim_proxy
    credential = h.server._credential

    def claim_proxy(worker, ident, effect_id, policy, preflight, *, recheck=False):
        if not recheck:
            seen["credential"] = seen["recheck"] = 0
            seen["armed"] = True  # the dispatcher's own preflight check came before
        else:
            seen["recheck"] += 1
            if (window, seen["recheck"]) in {("recheck_1", 1), ("recheck_2", 2)}:
                raise fault
        return claim(worker, ident, effect_id, policy, preflight, recheck=recheck)

    def _credential():
        seen["credential"] += 1
        if seen["armed"] and (window, seen["credential"]) in {
            ("credential_1", 1),
            ("credential_2", 2),
            ("credential_3", 3),
        }:
            raise fault
        return credential()

    monkeypatch.setattr(h.store, "claim_proxy", claim_proxy)
    monkeypatch.setattr(h.server, "_credential", _credential)
    if window == "ready":

        def ready(state):
            # The start's own preflight also asks ``ready``; only the one after the claim fails.
            if seen["armed"]:
                raise fault

        monkeypatch.setattr(h.server.safety, "ready", ready)


WINDOWS = [
    ("credential_1", "credential_recheck"),
    ("recheck_1", "recheck_refused"),
    ("credential_2", "credential_recheck"),
    ("ready", "guardian_not_ready"),
    ("recheck_2", "recheck_refused"),
    ("credential_3", "credential_recheck"),
]


def _assert_log(caplog, token):
    records = [r for r in caplog.records if "refused before the provider call" in r.getMessage()]
    assert len(records) == 1 and records[0].levelno == logging.WARNING
    message = records[0].getMessage()
    assert f"detail={token}" in message and "error_type=InjectedFault" in message
    assert "operation=create_stopped" in message
    assert not any(SECRET_TEXT in r.getMessage() or "10.1.2.3" in r.getMessage()
                   for r in caplog.records)


@pytest.mark.parametrize(("window", "token"), WINDOWS, ids=[w for w, _ in WINDOWS])
def test_a_create_failure_in_each_window_is_recorded_refused_and_reported_unsent(
    tmp_path, monkeypatch, caplog, window, token
):
    h = fixture(tmp_path, monkeypatch)
    reported = _guardian(h, monkeypatch)
    sent = _count_send(h, monkeypatch)
    factory = wire(h, *preflight(h, absent=True))
    _inject(h, monkeypatch, window)
    with caplog.at_level(logging.WARNING):
        state = dispatch(h, "create")
    assert sent == []
    assert not any(m == "POST" and p.endswith("/containers") for m, p, _, _ in factory.calls)
    receipt = state["receipts"][-1]
    assert receipt["proxy_reason"] == "admission_denied"
    assert receipt["proxy_detail"] == token and receipt["proxy_presend"] == token
    assert receipt["proxy_error_type"] == "InjectedFault"
    assert SECRET_TEXT not in json.dumps(state)
    (claim,) = _events(h, "salad_proxy.claim")
    (refused,) = _events(h, "salad_proxy.claim_refused")
    assert refused["nonce"] == claim["nonce"] and refused["action"] == "create"
    assert refused["detail"] == token and refused["provider_call_made"] is False
    assert refused["reason"] == "admission_denied"
    rejections = [b for b in reported if b["operation"] == "create_rejected"]
    assert len(rejections) == 1
    summary = rejections[0]["rejection"]
    assert summary["status"] == 0 and summary["title"] == "The create request was not sent"
    assert summary["detail"] == token  # never the bare summary (detail None)
    assert _claimed(h, state["proposal"]["operation_id"]) is False
    _assert_log(caplog, token)


@pytest.mark.parametrize(
    ("window", "token"),
    [("recheck_1", "recheck_refused"), ("ready", "guardian_not_ready")],
    ids=["recheck_1", "ready"],
)
def test_a_start_failure_before_the_call_is_recorded_refused_without_a_guardian_report(
    tmp_path, monkeypatch, caplog, window, token
):
    h = fixture(tmp_path, monkeypatch)
    reported = _guardian(h, monkeypatch)
    wire(h, *preflight(h, absent=True), (201, h.provider_group))
    dispatch(h, "create")
    assert _events(h, "salad_proxy.claim_refused") == []
    reported.clear()
    sent = _count_send(h, monkeypatch)
    factory = wire(h, *preflight(h, absent=False), (202, b""))
    _inject(h, monkeypatch, window)
    with caplog.at_level(logging.WARNING):
        state = dispatch(h, "start")
    assert sent == []
    assert not any(p.endswith("/start") for _, p, _, _ in factory.calls)
    receipt = state["receipts"][-1]
    assert receipt["proxy_reason"] == "admission_denied"
    assert receipt["proxy_detail"] == token and receipt["proxy_presend"] == token
    assert receipt["proxy_error_type"] == "InjectedFault"
    (refused,) = _events(h, "salad_proxy.claim_refused")
    assert refused["action"] == "start" and refused["detail"] == token
    assert [b for b in reported if b["operation"] == "create_rejected"] == []
    records = [r for r in caplog.records if "refused before the provider call" in r.getMessage()]
    assert len(records) == 1
    assert f"detail={token}" in records[0].getMessage()
    assert "operation=start" in records[0].getMessage()
    assert not any(SECRET_TEXT in r.getMessage() for r in caplog.records)


def test_a_failure_inside_the_provider_call_records_no_refusal(tmp_path, monkeypatch, caplog):
    h = fixture(tmp_path, monkeypatch)
    reported = _guardian(h, monkeypatch)
    sent = _count_send(h, monkeypatch, fail=InjectedFault(SECRET_TEXT))
    wire(h, *preflight(h, absent=True))
    with caplog.at_level(logging.WARNING):
        state = dispatch(h, "create")
    assert sent == ["create_stopped"]
    assert _events(h, "salad_proxy.claim")
    assert _events(h, "salad_proxy.claim_refused") == []
    assert not any("refused before the provider call" in r.getMessage() for r in caplog.records)
    receipt = state["receipts"][-1]
    assert receipt["proxy_reason"] == "provider_unavailable"
    assert receipt["proxy_presend"] is None and receipt["proxy_error_type"] is None
    assert [b for b in reported if b["operation"] == "create_rejected"] == []
    assert _claimed(h, state["proposal"]["operation_id"]) is True
