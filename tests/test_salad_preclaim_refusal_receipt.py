"""q-2768: a pre-claim refusal by the trusted server is recorded as a bare receipt (never
Forbidden), settles through the unclaimed proof, and nothing with an exchange is accepted."""

from __future__ import annotations

import sqlite3

import pytest
from test_remote_execution_routing import dispatch
from test_salad_server import fixture, preflight, wire

from tessera_control.remote_execution_models import ProviderReadback
from tessera_control.salad_precreate import effect_unsent
from tessera_control.salad_server import PRECLAIM_REFUSAL_DETAILS, _bare_preclaim_refusal
from tessera_control.store import Conflict, Forbidden, utc_now


def _bare(**over):
    body = ProviderReadback(
        state="unknown",
        observed_at="2026-11-28T15:00:00Z",
        provenance="provider",
        proxy_reason="admission_denied",
        proxy_detail="claim_conflict",
    ).model_dump(mode="json")
    return body | over


def test_the_bare_refusal_shape_is_accepted_and_nothing_else():
    assert _bare_preclaim_refusal(_bare())
    assert _bare_preclaim_refusal(_bare(proxy_detail=None))
    for over in (
        {"proxy_detail": "timeout"},
        {"proxy_detail": "non_2xx_5xx"},
        {"provider_id": "g1"},
        {"allocation_id": "a1"},
        {"request_id": "r1"},
        {"response_status": 500},
        {"cost_cents": 0},
        {"provider_rejection": {"x": 1}},
        {"proxy_field": "name"},
        {"proxy_request_kind": "create"},
        {"termination_confirmed": True},
        {"state": "stopped"},
        {"proxy_reason": "provider_unavailable"},
        {"provenance": "synthetic"},
        {"evidence": [{"kind": "x"}]},
    ):
        assert not _bare_preclaim_refusal(_bare(**over)), over
    assert not _bare_preclaim_refusal(None)
    assert "timeout" not in PRECLAIM_REFUSAL_DETAILS


def _claims(h, nonce):
    with sqlite3.connect(h.server.store.database_path) as db:
        return db.execute(
            "SELECT 1 FROM events WHERE event_type='salad_proxy.claim' "
            "AND json_extract(payload_json,'$.nonce')=?",
            (nonce,),
        ).fetchall()


@pytest.mark.parametrize(
    ("error", "detail"),
    [
        (Conflict("Fresh exact Salad target preflight required."), "claim_conflict"),
        (Forbidden("x"), "claim_forbidden"),
        (sqlite3.OperationalError("database is locked"), "claim_busy"),
    ],
)
def test_a_refused_first_claim_is_recorded_without_a_claim_and_proves_unsent(
    tmp_path, monkeypatch, error, detail
):
    h = fixture(tmp_path, monkeypatch)
    wire(h, *preflight(h, absent=True))
    store_type = type(h.server.store)
    original = store_type.claim_proxy
    seen = []

    def claim(self, *args, **kwargs):
        seen.append(1)
        raise error

    monkeypatch.setattr(store_type, "claim_proxy", claim)
    route = dispatch(h, "create")  # must not raise Forbidden
    receipt = route["receipts"][-1]
    assert receipt["provenance"] == "provider"
    assert (receipt["state"], receipt["proxy_reason"], receipt["proxy_detail"]) == (
        "unknown",
        "admission_denied",
        detail,
    )
    assert receipt["provider_id"] is None and not receipt["evidence"]
    assert len(seen) == 1  # no provider call followed the refusal
    effect = route["effects"][-1]
    assert effect_unsent(route, effect)
    assert not _claims(h, effect["id"])
    # The receipted effect can never be claimed afterwards.
    monkeypatch.setattr(store_type, "claim_proxy", original)
    with pytest.raises((Conflict, Forbidden)):
        h.server.store.claim_proxy(h.worker, route["id"], effect["id"], h.server.policy, {})


@pytest.mark.parametrize(
    "over",
    [
        {"provider_id": "g1"},
        {"request_id": "r1"},
        {"response_status": 500},
        {"proxy_detail": "timeout"},
    ],
)
def test_a_claimless_receipt_with_an_id_or_exchange_is_still_forbidden(tmp_path, monkeypatch, over):
    h = fixture(tmp_path, monkeypatch)
    intent = h.server.store.begin(h.worker, h.route["id"], "create", preflight_digest="0" * 64)
    effect_id = intent["effects"][-1]["id"]
    body = (
        ProviderReadback(
            state="unknown",
            observed_at=utc_now(),
            provenance="provider",
            proxy_reason="admission_denied",
        ).model_dump(mode="json")
        | over
    )
    with pytest.raises(Forbidden):
        h.server.store.record(h.worker, h.route["id"], effect_id, body)
    bare = dict(body) | {k: None for k in over} | {"termination_confirmed": False}
    assert h.server.store.record(h.worker, h.route["id"], effect_id, bare)["receipts"]


def test_a_single_launch_whose_real_claim_refuses_a_stale_preflight_is_recorded(
    tmp_path, monkeypatch
):
    """No overlapping route and no patched store: the one create's real use-time claim refuses
    the preflight as too old (the age bound is zero here, the intent screen's own bound is not),
    and the refusal is a recorded bare receipt, not Forbidden."""
    from tessera_control import remote_execution_salad as salad

    h = fixture(tmp_path, monkeypatch)
    wire(h, *preflight(h, absent=True))
    monkeypatch.setattr(salad, "PREFLIGHT_MAX_AGE_SECONDS", 0)
    monkeypatch.setattr(salad.preflight_refusal, "__kwdefaults__", {"max_age": 0})
    route = dispatch(h, "create")
    receipt = route["receipts"][-1]
    assert (receipt["state"], receipt["proxy_reason"], receipt["proxy_detail"]) == (
        "unknown",
        "admission_denied",
        "claim_conflict",
    )
    effect = route["effects"][-1]
    assert effect_unsent(route, effect) and not _claims(h, effect["id"])
    assert route["provider_id"] is None
