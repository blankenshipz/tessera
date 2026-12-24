"""Modal adapter over a fake client and a fake SDK module. No request leaves the process."""

from __future__ import annotations

import importlib
import json
import logging
import os
import pickle
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum, IntEnum
from types import SimpleNamespace

import pytest
from compute_vendor_payloads import (
    AMPLE,
    LEAK_ENV,
    LEAK_TOKEN,
    MODAL_CREDENTIAL,
    MODAL_TOKEN_ID,
    MODAL_TOKEN_SECRET,
    ModalHarness,
    limits,
    modal_sandbox,
    spec,
)
from pydantic import ValidationError

from tessera_control import compute_vendor_modal as modal
from tessera_control import compute_vendors as cv
from tessera_control.compute_vendor_errors import CapExceeded, ComputeVendorError
from tessera_control.compute_vendor_fixture import ManualClock, ScriptedFailure
from tessera_control.compute_vendor_money import enforce_caps
from tessera_control.compute_vendor_ops import bind_launch, launch_workload, observe_workload
from tessera_control.compute_vendor_secrets import VendorCredential
from tessera_control.compute_vendors import CatalogQuery, ResourceProfile, Termination

HALVES = (MODAL_TOKEN_ID, MODAL_TOKEN_SECRET)
AS_JSON = json.dumps(
    {"token_id": MODAL_TOKEN_ID, "token_secret": MODAL_TOKEN_SECRET}, separators=(",", ":")
)


def key(value=MODAL_CREDENTIAL):
    return VendorCredential(value, source="synthetic")


def open_adapter(client=None, credential=None, **settings):
    return modal.ModalAdapter.open(
        settings=modal.ModalSettings(**settings),
        credential=credential or key(),
        limits=limits(),
        clock=ManualClock().now,
        client=client,
    )


class Rig:
    """A world with a spec and its binding."""

    def __init__(self, one=None, settings=None, **bounds):
        self.world = ModalHarness().world(**bounds)
        if settings is not None:
            self.world.adapter = self.world._open(modal.ModalSettings(**settings))
        self.adapter, self.client = self.world.adapter, self.world.client
        self.spec = one or self.world.spec()
        now = self.world.clock.now()
        self.binding = bind_launch("modal", "attempt", 0, self.spec, now=now)

    def quote(self):
        return self.adapter.quote(self.spec, self.binding)

    def launch(self):
        quote, now = self.quote(), self.world.clock.now()
        decision = enforce_caps(quote, AMPLE, self.world.limits, self.spec, now)
        return self.adapter.launch(self.spec, self.binding, quote, decision)

    def fails(self, call=None):
        with pytest.raises(ComputeVendorError) as caught:
            (call or self.launch)()
        return caught.value

    @property
    def mutating(self):
        return [item.operation for item in self.world.requests if item.mutating]


# -- credential --------------------------------------------------------------------------------


@pytest.mark.parametrize("value", [MODAL_CREDENTIAL, AS_JSON])
def test_both_credential_forms(value):
    token = modal.parse_token(key(value))
    assert (token.token_id, token.token_secret) == HALVES
    assert token.redact(f"{value} {MODAL_TOKEN_SECRET} {MODAL_TOKEN_ID}") == " ".join(
        ["[redacted]"] * 3
    )


@pytest.mark.parametrize(
    "value",
    [
        MODAL_TOKEN_SECRET,
        f":{MODAL_TOKEN_SECRET}",
        f"{MODAL_TOKEN_ID}:",
        f"{MODAL_CREDENTIAL}:more",
        "{" + MODAL_TOKEN_SECRET,
        json.dumps({"token_secret": MODAL_TOKEN_SECRET}, separators=(",", ":")),
        AS_JSON[:-1] + ',"extra":"x"}',
        AS_JSON[:-1] + f',"token_secret":"{MODAL_TOKEN_SECRET}"}}',
        AS_JSON.replace(MODAL_TOKEN_ID, ""),
        AS_JSON.replace(MODAL_TOKEN_ID, "with\\u0020space"),
        AS_JSON.replace(MODAL_TOKEN_ID, "with:colon"),
        AS_JSON.replace(f'"{MODAL_TOKEN_ID}"', "7"),
    ],
)
def test_a_malformed_credential_is_refused_without_repeating_it(value):
    with pytest.raises(cv.VendorUnavailable, match="credential malformed") as caught:
        open_adapter(client=object(), credential=key(value))
    error = caught.value
    assert error.__context__ is None and error.__cause__ is None
    assert MODAL_TOKEN_SECRET not in repr(error) and MODAL_TOKEN_ID not in repr(error)


def test_the_token_does_not_print_or_pickle():
    token = modal.parse_token(key())
    assert not any(half in f"{token!r} {token}" for half in HALVES)
    with pytest.raises(TypeError):
        pickle.dumps(token)


def test_neither_half_leaves_through_a_log_or_an_error(caplog):
    # The last one is in no list: it is found because it is registered before the call.
    names = ("modal-client", "hpack", "hpack.hpack", "grpclib.protocol", "grpclib.unlisted")
    logging.getLogger(names[-1])

    class Loud:
        def check_auth(self):
            for name in names:
                logger = logging.getLogger(name)
                logger.warning("using %s and %s", *HALVES)
                # As hpack logs a header: a pair of bytes.
                logger.warning("adding %s", tuple(half.encode() for half in HALVES))
            raise RuntimeError(f"failed with {MODAL_TOKEN_ID} {MODAL_TOKEN_SECRET}")

    with caplog.at_level(logging.DEBUG), pytest.raises(ComputeVendorError) as caught:
        open_adapter(client=Loud()).check_credential()
    error = caught.value
    assert error.code == "client_error" and error.__context__ is None
    shown = caplog.text + repr(error) + repr(vars(error)) + json.dumps(error.to_json())
    for name in names:
        messages = [item.getMessage() for item in caplog.records if item.name == name]
        assert messages == [
            "using [redacted] and [redacted]",
            "adding (b'[redacted]', b'[redacted]')",
        ]
        assert logging.getLogger(name).filters == []
    assert not any(half in shown for half in HALVES)


# -- opening -----------------------------------------------------------------------------------


def without_sdk(monkeypatch):
    real = importlib.import_module

    def import_module(name, *arguments):
        if name == "modal":
            raise ModuleNotFoundError("No module named 'modal'")
        return real(name, *arguments)

    monkeypatch.setattr(importlib, "import_module", import_module)


def test_a_missing_sdk_fails_closed(monkeypatch):
    without_sdk(monkeypatch)
    with pytest.raises(cv.VendorUnavailable, match="modal SDK is not installed"):
        open_adapter()
    # The adapter itself is still listed, and works over another client.
    assert cv.vendor_class("modal") is modal.ModalAdapter
    assert open_adapter(client=object()).evidence_class == "synthetic"


def test_the_operator_file_opens_it(monkeypatch):
    without_sdk(monkeypatch)
    entry = cv.VendorEntry(
        vendor="modal",
        enabled=True,
        credential={"source": "env", "name": "TESSERA_COMPUTE_MODAL"},
        limits=limits(),
        settings={"gpu_rates_usd_per_hour": {"A10": "-1"}},
    )
    environ = {"TESSERA_COMPUTE_MODAL": MODAL_CREDENTIAL}
    with pytest.raises(cv.VendorUnavailable, match="settings are invalid"):
        cv.open_vendor(entry, environ=environ)
    entry = entry.model_copy(update={"settings": {}})
    with pytest.raises(cv.VendorUnavailable, match="not installed"):
        cv.open_vendor(entry, environ=environ)


def test_a_transport_without_a_client_is_refused(sdk):
    options = {
        "settings": None,
        "credential": key(),
        "transport": object(),
        "limits": limits(),
        "clock": ManualClock().now,
    }
    with pytest.raises(cv.VendorUnavailable, match="does not use HTTP transport"):
        modal.ModalAdapter.open(**options)
    assert modal.ModalAdapter.open(**options, client=object()).evidence_class == "synthetic"
    entry = cv.VendorEntry(
        vendor="modal",
        enabled=True,
        credential={"source": "env", "name": "TESSERA_COMPUTE_MODAL"},
        limits=limits(),
    )
    environ = {"TESSERA_COMPUTE_MODAL": MODAL_CREDENTIAL}
    with pytest.raises(cv.VendorUnavailable, match="does not use HTTP transport"):
        cv.open_vendor(entry, environ=environ, transport=object())
    # The usual way in gives it none.
    assert cv.open_vendor(entry, environ=environ).evidence_class == "live"
    assert sdk.calls == []


@pytest.mark.parametrize(
    "rates",
    [
        {"A10": "0"},
        {"A10": "-1"},
        {"A10": "1e2"},
        {"A10": "free"},
        {"A10": 1.5},
        {"A10": None},
        {"UNLISTED": "1"},
        {"A10": "1", "A10G": "1"},
        ["A10"],
    ],
)
def test_operator_rates_are_checked(rates):
    with pytest.raises(ValidationError):
        modal.ModalSettings(gpu_rates_usd_per_hour=rates)


# -- catalog and quote -------------------------------------------------------------------------

EXTRAS = 4 * modal.CPU_USD_PER_CORE_HOUR + 16 * modal.MEMORY_USD_PER_GIB_HOUR


def test_the_catalog_is_the_published_list():
    rig = Rig()
    offers = rig.adapter.catalog(CatalogQuery())
    assert {offer.vendor_gpu_id for offer in offers} == set(modal.PUBLISHED_GPUS)
    assert rig.world.requests == []
    rates = [Decimal(offer.hourly_rate_usd) for offer in offers]
    assert rates == sorted(rates)
    offer = next(offer for offer in offers if offer.vendor_gpu_id == "A10")
    # The GPU, and the CPU and memory that are billed on top of it.
    assert Decimal(offer.hourly_rate_usd) == Decimal("0.99") + EXTRAS == Decimal("1.94184")
    assert (offer.region, offer.availability, offer.pricing) == ("auto", "available", "on_demand")
    assert (offer.host_trust, offer.rate_basis) == ("vendor_managed", "published_list")
    assert (offer.tier, offer.vcpus, offer.memory_gb) == ("vram_24", 8, 16)


def test_the_catalog_filters():
    catalog = Rig().adapter.catalog
    assert catalog(CatalogQuery(pricing="spot")) == ()
    assert catalog(CatalogQuery(vendor_gpu_id="UNLISTED")) == ()
    assert catalog(CatalogQuery(vendor_gpu_id="A10", gpu_count=5)) == ()
    assert [o.vendor_gpu_id for o in catalog(CatalogQuery(vendor_gpu_id="A10G"))] == ["A10"]
    assert {o.vendor_gpu_id for o in catalog(CatalogQuery(tier="vram_80"))} == {
        "A100-80GB",
        "H100",
    }
    assert len(catalog(CatalogQuery(limit=2))) == 2


def test_a_region_costs_more():
    query = CatalogQuery(vendor_gpu_id="A10", regions=("us", "us-east"))
    found = {o.region: Decimal(o.hourly_rate_usd) for o in Rig().adapter.catalog(query)}
    base = Decimal("0.99") + EXTRAS
    assert found == {"us": base * Decimal("1.15"), "us-east": base * Decimal("1.75")}
    # Both kinds at once are priced at the higher multiplier.
    profile = ResourceProfile(vendor_gpu_id="A10", regions=("us", "us-east"))
    quote = Rig(one=spec(profile=profile)).quote()
    assert Decimal(quote.hourly_rate_usd) == base * Decimal("1.75")


def test_an_operator_rate_replaces_the_gpu_price_only():
    quote = Rig(settings={"gpu_rates_usd_per_hour": {"A10G": "0.50"}}).quote()
    assert Decimal(quote.hourly_rate_usd) == Decimal("0.50") + EXTRAS
    assert quote.rate_basis == "operator_rate_table"


def test_the_quote():
    quote = Rig().quote()
    # 900 s to provision + 3600 s to run + 120 s to stop.
    assert quote.billed_seconds_bound == 4620
    assert (quote.compute_cents, quote.storage_cents) == (250, 0)
    assert quote.deadline_enforcement == "vendor_native"
    assert quote.unmetered == ("network_transfer",)


def test_resource_floors_raise_the_price():
    profile = ResourceProfile(vendor_gpu_id="A10", min_vcpus=17, min_memory_gb=64)
    rig = Rig(one=spec(profile=profile))
    quote = rig.quote()
    assert Decimal(quote.hourly_rate_usd) == (
        Decimal("0.99") + 9 * modal.CPU_USD_PER_CORE_HOUR + 64 * modal.MEMORY_USD_PER_GIB_HOUR
    )
    body = rig.adapter.build_launch_request(rig.spec, rig.binding, quote).json_body
    assert (body["cpu_cores"], body["memory_mib"]) == (9, 65536)


def test_an_unlisted_gpu_has_no_known_price():
    rig = Rig(one=spec("UNLISTED"))
    assert rig.quote().hourly_rate_usd is None
    with pytest.raises(CapExceeded, match="rate_unknown"):
        rig.launch()
    assert rig.mutating == []


@pytest.mark.parametrize(
    ("profile", "code"),
    [
        ({"pricing": "spot"}, "pricing_unsupported"),
        ({"disk_gb": 513}, "disk_unsupported"),
        ({"gpu_count": 5}, "gpu_count_unsupported"),
        ({"regions": ("moon-1",)}, "region_unsupported"),
    ],
)
def test_quote_refusals(profile, code):
    rig = Rig(one=spec(profile=ResourceProfile(vendor_gpu_id="A10", **profile)))
    assert rig.fails(rig.quote).code == code


# -- launch ------------------------------------------------------------------------------------


def test_the_plan_is_exact():
    one = spec("A10", entrypoint=("/run",), env={"A": LEAK_ENV})
    rig = Rig(one=one)
    request = rig.adapter.build_launch_request(rig.spec, rig.binding, rig.quote())
    name = rig.binding.workload_name
    assert request.json_body == {
        "name": name,
        "app_name": "tessera",
        "environment_name": None,
        "image": one.image,
        "entrypoint": ["/run"],
        "command": ["echo", "hello"],
        "env": {"A": LEAK_ENV},
        "gpu": "A10:1",
        "cpu_cores": 4,
        "memory_mib": 16384,
        "disk_gb": 20,
        "regions": [],
        "timeout_seconds": 4500,
        "tags": {
            "tessera-workload": name,
            "tessera-rate-usd-per-hour": "1.94184",
            "tessera-created": "20260101T000000Z",
            "tessera-deadline": "20260101T011500Z",
        },
    }
    assert LEAK_ENV not in repr(request)


def test_the_plan_does_not_change_between_the_intent_and_the_launch():
    rig = Rig()
    quote = rig.quote()
    first = rig.adapter.build_launch_request(rig.spec, rig.binding, quote).digest()
    rig.world.clock.advance(60)
    assert rig.adapter.build_launch_request(rig.spec, rig.binding, quote).digest() == first


def test_no_larger_gpu_is_accepted():
    rig = Rig(one=spec(profile=ResourceProfile(vendor_gpu_id="H100", gpu_count=2)))
    body = rig.adapter.build_launch_request(rig.spec, rig.binding, rig.quote()).json_body
    assert body["gpu"] == "H100!:2"


def test_a_run_longer_than_a_day_is_refused():
    rig = Rig(one=spec("A10", max_runtime_seconds=86400), max_runtime_seconds=86400)
    assert rig.fails().code == "timeout_unsupported"
    assert rig.mutating == []


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"hourly_rate_usd": "9.99"}, "launched_rate_above_quote"),
        ({"hourly_rate_usd": None}, "launched_rate_above_quote"),
        ({"name": "other"}, "launch_echo_mismatch"),
        ({"name": None}, "launch_echo_mismatch"),
    ],
)
def test_a_sandbox_that_differs_from_the_quote_is_terminated(change, code):
    rig = Rig()
    create = rig.client.create_sandbox

    def altered(payload):
        reply = create(payload)
        rig.client.sandboxes[reply["sandbox_id"]].update(change)
        return reply

    rig.client.create_sandbox = altered
    error = rig.fails()
    assert (error.code, error.external_id, error.effect_unknown) == (code, "sb-1", False)
    assert rig.client.sandboxes["sb-1"]["state"] == "terminated"


def test_an_unproved_rollback_is_an_unknown_effect():
    rig = Rig()
    rig.client.launched_rate = "9.99"
    rig.world.fail_next("delete", ScriptedFailure(500))
    assert rig.fails().effect_unknown
    # Terminating, but not yet seen to be over.
    rig = Rig()
    rig.client.launched_rate = "9.99"
    rig.client.terminate_sandbox = lambda external_id: {"sandbox_id": external_id}
    assert rig.fails().effect_unknown


def test_a_sandbox_that_is_not_visible_yet_is_not_reported_gone():
    rig = Rig()
    rig.client.create_sandbox = lambda payload: {"sandbox_id": "sb-unseen"}
    error = rig.fails()
    assert (error.external_id, error.effect_unknown) == ("sb-unseen", True)


def replayed(rig, adapter=None):
    world = rig.world
    timing = {"now": world.clock.now, "sleep": world.clock.sleep, "clock": world.clock.monotonic}
    return launch_workload(
        adapter or rig.adapter, rig.spec, rig.binding, AMPLE, world.limits, world.sink, **timing
    )


def test_a_replay_after_the_sandbox_ended_returns_that_one():
    rig = Rig()
    first = replayed(rig)
    assert first.created
    rig.client.finish(first.external_id, "exited", 0)
    assert rig.adapter.find(rig.binding.workload_name) == ()  # the vendor no longer lists it
    again = replayed(rig)
    assert (again.created, again.external_id, again.quote) == (False, first.external_id, None)
    assert again.observation.termination == Termination("completed", 0)
    assert rig.mutating == ["create_sandbox"]
    assert rig.world.sink.receipts[-1].kind == "observe"


def test_a_listed_ended_sandbox_stops_a_replay_from_another_process():
    rig = Rig()
    first = replayed(rig)
    rig.client.finish(first.external_id, "timeout", 124)
    rig.client.list_sandboxes = lambda name: [dict(row) for row in rig.client.sandboxes.values()]
    again = replayed(rig, rig.world._open(None))
    assert (again.created, again.external_id) == (False, first.external_id)
    assert rig.mutating == ["create_sandbox"]


def test_a_replay_is_refused_when_the_first_sandbox_cannot_be_read():
    rig = Rig()
    first = replayed(rig)
    rig.client.sandboxes.clear()
    with pytest.raises(ComputeVendorError, match="workload_already_launched") as caught:
        replayed(rig)
    assert caught.value.external_id == first.external_id and caught.value.effect_unknown
    assert rig.mutating == ["create_sandbox"]


@pytest.mark.parametrize("reply", [None, "text", {}, {"sandbox_id": 5}, {"sandbox_id": "../x"}])
def test_a_create_reply_without_an_id_is_an_unknown_effect(reply):
    rig = Rig()
    rig.client.create_sandbox = lambda payload: reply
    error = rig.fails()
    assert (error.code, error.effect_unknown) == ("malformed_response", True)


# -- observe -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reason", "code", "state", "termination"),
    [
        ("exited", 0, "exited", Termination("completed", 0)),
        ("failed", 3, "exited", Termination("nonzero_exit", 3)),
        ("timeout", 124, "exited", Termination("deadline")),
        ("user_terminated", 137, "exited", Termination("stopped")),
        ("app_stopped", None, "exited", Termination("stopped")),
        ("preempted", None, "interrupted", Termination("interrupted")),
        ("platform_error", None, "failed", Termination("vendor_failure")),
        ("start_failed", 1, "failed", Termination("vendor_failure")),
        ("scheduling_timeout", None, "failed", Termination("vendor_failure")),
        (None, 0, "exited", Termination("completed", 0)),
        ("new_reason", 1, "exited", Termination("nonzero_exit", 1)),
        ("new_reason", None, "terminated", Termination("unknown")),
        (None, True, "terminated", Termination("unknown")),
    ],
)
def test_how_a_sandbox_ended(reason, code, state, termination):
    rig = Rig()
    rig.client.sandboxes["sb-1"] = modal_sandbox()
    rig.client.finish("sb-1", reason, code)
    found = rig.adapter.observe("sb-1")
    assert (found.state, found.termination) == (state, termination)
    assert found.cost.billing_active is False


@pytest.mark.parametrize("state", [None, 5, "", "RUNNING", "hibernating"])
def test_an_unknown_state_is_never_terminal(state):
    rig = Rig()
    rig.client.sandboxes["sb-1"] = modal_sandbox(state=state, exit_code=0)
    found = rig.adapter.observe("sb-1")
    assert (found.state, found.termination) == ("unknown", None)
    assert found.cost.billing_active is True


def test_observe_keeps_only_listed_fields():
    rig = Rig()
    rig.client.sandboxes["sb-1"] = modal_sandbox()
    found = rig.adapter.observe("sb-1")
    text = repr(found) + json.dumps(found.to_json())
    for hidden in (LEAK_ENV, LEAK_TOKEN, "connect_token", "command"):
        assert hidden not in text
    assert found.deadline_at == "2026-01-01T01:15:00Z" and len(found.raw_digest) == 64


def test_the_estimate_ends_with_the_sandbox():
    rig = Rig()
    rig.client.sandboxes["sb-1"] = modal_sandbox()
    rig.world.clock.advance(1800)
    rig.client.finish("sb-1", "exited", 0)
    rig.world.clock.advance(7200)
    cost = rig.adapter.observe("sb-1").cost
    assert (cost.runtime_seconds, cost.estimated_cents, cost.final) == (1800, 98, False)


@pytest.mark.parametrize(
    "row", ["text", {}, {"sandbox_id": "sb-2"}, {"sandbox_id": "sb-1", "x": {1}}]
)
def test_a_malformed_sandbox(row):
    rig = Rig()
    rig.client.read_sandbox = lambda external_id: row
    assert rig.fails(lambda: rig.adapter.observe("sb-1")).code == "malformed_response"


@pytest.mark.parametrize("bad", ["", "1", "sb-", "sb-a/b", None, "ap-1"])
def test_a_sandbox_id_is_checked(bad):
    rig = Rig()
    for method in (rig.adapter.observe, rig.adapter.stop, rig.adapter.cleanup):
        assert rig.fails(lambda method=method: method(bad)).code == "external_id_invalid"
    assert rig.world.requests == []


def test_a_list_that_ignores_the_name_is_refused():
    rig = Rig()
    rig.client.list_sandboxes = lambda name: [modal_sandbox(name="someone-else")]
    assert rig.fails(lambda: rig.adapter.find("tsr-x")).code == "filter_not_applied"


def test_a_timeout_is_the_deadline_in_a_receipt():
    rig = Rig()
    world = rig.world
    timing = {"now": world.clock.now, "sleep": world.clock.sleep, "clock": world.clock.monotonic}
    launched = launch_workload(
        rig.adapter, rig.spec, rig.binding, AMPLE, world.limits, world.sink, **timing
    )
    world.clock.advance(4500)
    rig.client.finish(launched.external_id, "timeout", 124)
    observe_workload(rig.adapter, rig.binding, launched.external_id, world.sink, **timing)
    last = world.sink.receipts[-1]
    assert last.observation["termination"] == {"reason": "deadline", "exit_code": None}
    assert last.evidence_class == "synthetic"


# -- stop and settlement -----------------------------------------------------------------------


def test_stop_and_cleanup_are_idempotent():
    rig = Rig()
    external_id = rig.launch().external_id
    assert rig.adapter.stop(external_id).basis == "stopped"
    assert rig.adapter.stop(external_id).basis == "already_stopped"
    assert rig.adapter.cleanup(external_id).basis == "deleted"
    assert rig.adapter.cleanup(external_id).basis == "already_absent"
    assert rig.adapter.stop(external_id).basis == "already_stopped"
    assert rig.adapter.stop("sb-absent").basis == "absent"
    assert rig.adapter.cleanup("sb-absent").basis == "already_absent"


def test_an_unreadable_sandbox_is_terminated_all_the_same():
    rig = Rig()
    external_id = rig.launch().external_id
    rig.world.fail_next("read", ScriptedFailure(500))
    assert rig.adapter.stop(external_id).basis == "stopped"
    rig.world.fail_next("read", ScriptedFailure(500))
    assert rig.adapter.cleanup(external_id).basis == "deleted"


def test_settlement_needs_both_reads():
    rig = Rig()
    name = rig.binding.workload_name
    external_id = rig.launch().external_id
    settled = lambda: rig.adapter.confirm_settled(external_id, name).settled  # noqa: E731
    assert not settled()
    rig.adapter.stop(external_id)
    assert not settled()  # still shutting down
    rig.adapter.cleanup(external_id)
    assert settled()
    duplicate = rig.world.add_duplicate(name)
    assert not settled()
    rig.client.finish(duplicate, "exited", 0)
    assert settled()
    rig.world.fail_next("read", ScriptedFailure(500), after=1)
    assert not settled()


# -- errors ------------------------------------------------------------------------------------


def sdk_error(name, *bases):
    return type(name, bases or (Exception,), {})(f"about {LEAK_TOKEN}")


@pytest.mark.parametrize(
    ("error", "read", "create", "unknown"),
    [
        (sdk_error("AuthError"), "auth credential_rejected", None, False),
        (sdk_error("PermissionDeniedError"), "auth forbidden", None, False),
        (sdk_error("NotFoundError"), "not_found not_found", None, False),
        (sdk_error("InvalidError"), "invalid_request request_rejected", None, False),
        (sdk_error("ImageBuildError"), "invalid_request image_build_failed", None, False),
        (
            sdk_error("AlreadyExistsError"),
            "invalid_request conflict",
            "invalid_request workload_name_in_use",
            True,
        ),
        (
            sdk_error("ResourceExhaustedError"),
            "rate_limit rate_limited",
            "quota_capacity resource_exhausted",
            False,
        ),
        (sdk_error("InternalError"), "vendor_internal server_error", None, True),
        (sdk_error("ServiceError"), "transient_transport reset_sent", None, True),
        (sdk_error("ClientClosed"), "transient_transport other_not_sent", None, False),
        (
            sdk_error("SandboxTimeoutError", TimeoutError),
            "transient_transport timeout_sent",
            None,
            True,
        ),
        (ConnectionResetError("x"), "transient_transport reset_sent", None, True),
        (sdk_error("Unheard"), "vendor_internal client_error", None, True),
    ],
)
def test_sdk_errors_become_closed_ones(error, read, create, unknown):
    for mutating, expected in ((False, read), (True, create or read)):
        found = modal.classify_client_error(error, "call", mutating=mutating)
        assert f"{found.kind} {found.code}" == expected
        assert found.effect_unknown is (unknown and mutating)
        assert found.http_status is None
        assert LEAK_TOKEN not in str(found) + json.dumps(found.to_json())


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        ("UNAUTHENTICATED", "auth"),
        ("NOT_FOUND", "not_found"),
        ("UNAVAILABLE", "transient_transport"),
        ("RESOURCE_EXHAUSTED", "rate_limit"),
        ("NEW_STATUS", "vendor_internal"),
    ],
)
def test_a_bare_grpc_error(status, kind):
    error = sdk_error("GRPCError")
    error.status = SimpleNamespace(name=status)
    assert modal.classify_client_error(error, "call", mutating=False).kind == kind


def test_retry_after_is_bounded():
    for after, expected in ((7, 7), ("7", 7), (99999, None), ("soon", None), (None, None)):
        error = modal.ModalClientError(429, retry_after=after)
        found = modal.classify_client_error(error, "call", mutating=False)
        assert (found.kind, found.retry_after_seconds) == ("rate_limit", expected)


# -- the SDK client ----------------------------------------------------------------------------


class _Word(Enum):
    READY = "ready"
    TERMINATED = "terminated"
    TIMEOUT = "timeout"


class _Number(IntEnum):
    SANDBOX_STATE_RUNNING = 2
    SANDBOX_STATE_TERMINATED = 3
    SANDBOX_TERMINATION_REASON_TIMEOUT = 4


def sdk_status(state="SANDBOX_STATE_RUNNING", reason=None):
    """The documented fields only: no exit code and no time."""
    return SimpleNamespace(
        state=2 if reason is None else 3,
        state_name=state,
        termination_reason=None if reason is None else 4,
        termination_reason_name=reason,
        is_running=reason is None,
        terminated_with_error=reason is not None,
    )


class FakeSdk:
    """The part of the ``modal`` module that the client uses, recording what it is given."""

    class exception:  # noqa: N801 - the SDK's module name
        class NotFoundError(Exception):
            pass

    def __init__(self):
        self.calls = []
        self.app_exists = False
        self.current, self.exit_code = sdk_status(), None
        self.tags = {}
        sdk = self

        class Sandbox:
            object_id = "sb-live1"

            @staticmethod
            def create(*command, **options):
                sdk.calls.append(("create", command, options))
                sdk.tags = options["tags"]
                return Sandbox()

            @staticmethod
            def from_id(external_id, *, client):
                assert client == "connection"
                return Sandbox()

            @staticmethod
            def list(*, app_id, tags, client):
                sdk.calls.append(("list", app_id, tags))
                yield Sandbox()

            def status(self):
                return sdk.current

            returncode = None  # until it is polled

            def poll(self):
                self.returncode = sdk.exit_code
                return self.returncode

            def get_tags(self):
                return dict(sdk.tags)

            def terminate(self):
                sdk.current = sdk_status(
                    "SANDBOX_STATE_TERMINATED", "SANDBOX_TERMINATION_REASON_TIMEOUT"
                )
                sdk.exit_code = 124

        self.Sandbox = Sandbox
        self.Client = SimpleNamespace(from_credentials=self._connect)
        self.App = SimpleNamespace(lookup=self._lookup)
        self.Image = SimpleNamespace(from_registry=self._image)

    def _connect(self, token_id, token_secret):
        self.calls.append(("connect", token_id == HALVES[0] and token_secret == HALVES[1]))
        return "connection"

    def _lookup(self, name, *, client, environment_name, create_if_missing):
        self.calls.append(("lookup", name, create_if_missing))
        if not self.app_exists and not create_if_missing:
            raise self.exception.NotFoundError
        self.app_exists = True
        return SimpleNamespace(app_id="ap-1")

    def _image(self, reference):
        return SimpleNamespace(entrypoint=lambda words: (reference, words))


@pytest.fixture
def sdk(monkeypatch):
    fake, real = FakeSdk(), importlib.import_module
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda name, *arguments: fake if name == "modal" else real(name, *arguments),
    )
    return fake


def test_the_sdk_client(sdk):
    adapter = open_adapter()
    # A stand-in module, but the class only the default client gets.
    assert adapter.evidence_class == "live"
    assert sdk.calls == []  # opening makes no request
    one = spec("A10", entrypoint=("/run",))
    binding = bind_launch("modal", "attempt", 0, one, now=datetime(2026, 1, 1, tzinfo=UTC))
    adapter.check_credential()
    assert adapter.find(binding.workload_name) == ()
    assert ("lookup", "tessera", True) not in sdk.calls  # reads create no app
    quote = adapter.quote(one, binding)
    decision = enforce_caps(quote, AMPLE, limits(), one, datetime(2026, 1, 1, tzinfo=UTC))
    result = adapter.launch(one, binding, quote, decision)
    assert (result.external_id, result.observation.state) == ("sb-live1", "running")
    assert result.observation.cost.hourly_rate_usd == quote.hourly_rate_usd
    _, command, options = next(call for call in sdk.calls if call[0] == "create")
    assert command == ("echo", "hello")
    assert options.pop("app").app_id == "ap-1"
    assert options == {
        "name": binding.workload_name,
        "tags": options["tags"],
        "image": (one.image, ["/run"]),
        "env": {"SETTING": "on"},
        "timeout": 4500,
        "gpu": "A10:1",
        "region": None,
        "cpu": (4, 4),
        "memory": (16384, 16384),
        "client": "connection",
    }
    assert [item.external_id for item in adapter.find(binding.workload_name)] == ["sb-live1"]
    assert sdk.calls[-1] == ("list", "ap-1", {"tessera-workload": binding.workload_name})
    assert adapter.stop("sb-live1").basis == "stopped"
    ended = adapter.observe("sb-live1")
    assert ended.termination == Termination("deadline")
    assert ended.raw_status["exit_code"] == 124
    # The end is not documented, so no runtime is made up.
    assert (ended.cost.runtime_seconds, ended.cost.basis) == (None, "unknown")
    assert ended.cost.billing_active is False
    assert sdk.calls.count(("connect", True)) == 1


@pytest.mark.parametrize(
    ("status", "state", "reason"),
    [
        (sdk_status("RUNNING"), "running", None),
        (sdk_status("terminated", "timeout"), "terminated", "timeout"),
        (SimpleNamespace(state=_Word.READY, termination_reason=None), "ready", None),
        (
            SimpleNamespace(state=_Word.TERMINATED, termination_reason=_Word.TIMEOUT),
            "terminated",
            "timeout",
        ),
        (
            SimpleNamespace(
                state=_Number.SANDBOX_STATE_TERMINATED,
                termination_reason=_Number.SANDBOX_TERMINATION_REASON_TIMEOUT,
            ),
            "terminated",
            "timeout",
        ),
        (SimpleNamespace(state=_Number.SANDBOX_STATE_RUNNING), "running", None),
        (SimpleNamespace(state=SimpleNamespace(value="Running")), "running", None),
        (SimpleNamespace(state="RUNNING", state_name=""), "running", None),
        (SimpleNamespace(state=2, termination_reason=0), "unknown", None),
        (SimpleNamespace(), "unknown", None),
    ],
)
def test_the_forms_of_an_sdk_status(sdk, status, state, reason):
    sdk.current = status
    row = open_adapter()._client.read_sandbox("sb-live1")
    assert (row["state"], row["termination_reason"]) == (state, reason)
    assert (row["exit_code"], row["finished_at"]) == (None, None)


@pytest.mark.parametrize(
    ("sandbox", "status", "code"),
    [
        ({"returncode": 0, "poll": lambda: 9}, {}, 0),
        ({"returncode": lambda: 3}, {}, 3),
        ({"returncode": lambda: None, "poll": lambda: 4}, {}, 4),
        ({"returncode": None, "poll": lambda: 5}, {"exit_code": 9}, 5),
        ({"returncode": True, "poll": lambda: False}, {"exit_code": 6}, 6),
        ({}, {"exit_code": 7}, 7),
        ({}, {"exit_code": True}, None),
        ({}, {}, None),
    ],
)
def test_where_an_exit_code_is_read(sandbox, status, code):
    found = modal._exit_code(SimpleNamespace(**sandbox), SimpleNamespace(**status))
    assert found == code and type(found) is type(code)


@pytest.mark.parametrize(
    ("since", "runtime"),
    [
        (datetime(2026, 1, 1, 1, tzinfo=UTC), 3600),
        ("2026-01-01T01:00:00Z", 3600),
        (datetime(2026, 1, 1, 1, tzinfo=UTC).timestamp(), 3600),
        (datetime(2026, 1, 1, 1), None),  # no time zone
        ("soon", None),
        (float("nan"), None),
        (1e30, None),
        (True, None),
        (object(), None),
    ],
)
def test_an_end_time_is_used_when_the_sdk_gives_one(sdk, since, runtime):
    sdk.current = sdk_status("TERMINATED", "TIMEOUT")
    sdk.current.since = since
    sdk.tags = {modal.TAG_CREATED: "20260101T000000Z", modal.TAG_RATE: "1"}
    assert open_adapter().observe("sb-live1").cost.runtime_seconds == runtime


def test_an_sdk_without_a_sandbox_status_is_refused(sdk):
    sdk.Sandbox = object
    with pytest.raises(cv.VendorUnavailable, match="too old"):
        open_adapter()


AMBIENT = {
    "MODAL_SERVER_URL": "https://elsewhere.test",
    "MODAL_ENVIRONMENT": "someone-elses",
    "MODAL_PROFILE": "other",
    "MODAL_TOKEN_ID": "ak-ambient",
    "MODAL_TOKEN_SECRET": "as-ambient",
    "MODAL_CONFIG_PATH": "/ambient/modal.toml",
}


@pytest.mark.parametrize("environment", [None, "research"])
def test_ambient_modal_configuration_is_hidden_from_the_sdk(sdk, monkeypatch, environment):
    for name, value in AMBIENT.items():
        monkeypatch.setenv(name, value)
    seen = []

    def note():
        seen.append({k: v for k, v in os.environ.items() if k.startswith("MODAL_")})

    def connect(token_id, token_secret):
        note()
        assert (token_id, token_secret) == HALVES
        return "connection"

    def lookup(name, *, client, environment_name, create_if_missing):
        note()
        assert environment_name == environment
        return SimpleNamespace(app_id="ap-1")

    sdk.Client.from_credentials, sdk.App.lookup = connect, lookup
    adapter = open_adapter(environment_name=environment)
    adapter.check_credential()
    adapter.observe("sb-live1")
    assert seen and all(
        found
        == {
            "MODAL_CONFIG_PATH": os.devnull,
            "MODAL_SERVER_URL": "https://api.modal.com",
            "MODAL_ENVIRONMENT": environment or "",
        }
        for found in seen
    )
    assert {name: os.environ[name] for name in AMBIENT} == AMBIENT  # given back afterwards


def test_the_ambient_configuration_returns_after_an_sdk_failure(monkeypatch):
    monkeypatch.setenv("MODAL_PROFILE", "other")
    monkeypatch.delenv("MODAL_SERVER_URL", raising=False)
    with pytest.raises(RuntimeError), modal.pinned_sdk_environment(None):
        assert "MODAL_PROFILE" not in os.environ
        raise RuntimeError
    assert os.environ["MODAL_PROFILE"] == "other" and "MODAL_SERVER_URL" not in os.environ


def test_an_sdk_that_ignores_the_pinned_server_is_refused(sdk):
    values = {"server_url": "https://elsewhere.test"}
    sdk.config = SimpleNamespace(config=values)
    with pytest.raises(cv.VendorUnavailable, match="pinned server"):
        open_adapter()
    values["server_url"] = "https://api.modal.com"
    assert open_adapter().evidence_class == "live"
    assert sdk.calls == []


def test_a_forged_decision_reaches_no_client():
    rig = Rig()
    quote = rig.quote()
    decision = enforce_caps(quote, AMPLE, rig.world.limits, rig.spec, rig.world.clock.now())
    forged = replace(decision, quote_digest="0" * 64)
    with pytest.raises(CapExceeded):
        rig.adapter.launch(rig.spec, rig.binding, quote, forged)
    assert rig.world.requests == []
