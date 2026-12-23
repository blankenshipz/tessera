"""Vast.ai adapter against scripted responses. No request leaves the process."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from compute_vendor_payloads import (
    AMPLE,
    LEAK_ENV,
    LEAK_TOKEN,
    credential,
    limits,
    spec,
    vast_instance,
    vast_list,
    vast_offer,
)
from pydantic import ValidationError

from tessera_control.compute_vendor_errors import CapExceeded, ComputeVendorError
from tessera_control.compute_vendor_fixture import (
    ManualClock,
    ScriptedFailure,
    ScriptedVendorTransport,
    json_reply,
)
from tessera_control.compute_vendor_http import VendorHttpResponse
from tessera_control.compute_vendor_money import enforce_caps
from tessera_control.compute_vendor_ops import bind_launch
from tessera_control.compute_vendor_vast import VastAdapter, VastSettings
from tessera_control.compute_vendors import CatalogQuery, ResourceProfile, Termination

LIST = "/api/v1/instances"
SEARCH = "/api/v0/bundles"
ASK = "/api/v0/asks/7001/"
ONE = "/api/v0/instances/501"
DONE = json_reply(200, {"success": True})
CREATED = json_reply(200, {"success": True, "new_contract": 501})
EMPTY = json_reply(200, vast_list())


class Recording(ScriptedVendorTransport):
    """Also keeps request bodies; these tests check them and hold no real secret."""

    def __init__(self, script):
        super().__init__(script)
        self.bodies = []

    def send(self, request, one):
        self.bodies.append(request.json_body)
        return super().send(request, one)


class Rig:
    def __init__(self, *script, settings=None, one=None, **bounds):
        self.clock = ManualClock()
        self.limits = limits(
            **({"reserve_cents": 25, "allow_caller_watchdog_deadline": True} | bounds)
        )
        self.settings = VastSettings(**(settings or {}))
        self.spec = one or spec("RTX_4090")
        self.binding = bind_launch("vast", "attempt", 0, self.spec, now=self.clock.now())
        self.transport = Recording(script)
        self.adapter = self._open(self.transport)

    def _open(self, transport):
        return VastAdapter.open(
            settings=self.settings,
            credential=credential(),
            transport=transport,
            limits=self.limits,
            clock=self.clock.now,
        )

    def quote(self, *offers):
        reply = json_reply(200, {"offers": list(offers or [vast_offer()])})
        adapter = self._open(ScriptedVendorTransport([("POST", SEARCH, reply)]))
        return adapter.quote(self.spec, self.binding)

    def decide(self, quote):
        return enforce_caps(quote, AMPLE, self.limits, self.spec, self.clock.now())

    def row(self, **changes):
        return vast_instance(**({"label": self.binding.workload_name} | changes))

    def launch(self):
        quote = self.quote()
        return self.adapter.launch(self.spec, self.binding, quote, self.decide(quote))

    def fails(self, call=None):
        with pytest.raises(ComputeVendorError) as caught:
            (call or self.launch)()
        self.transport.assert_done()
        error = caught.value
        assert LEAK_TOKEN not in str(error) + json.dumps(error.to_json())
        return error


def one_instance(row):
    return json_reply(200, {"instances": row})


# -- search ------------------------------------------------------------------------------------


def _catalog(*offers, query=None, **settings):
    reply = json_reply(200, {"offers": list(offers)})
    rig = Rig(("POST", SEARCH, reply), settings=settings)
    return rig.adapter.catalog(query or CatalogQuery()), rig


def test_the_search_body():
    query = CatalogQuery(tier="vram_24", vendor_gpu_id="RTX_4090", regions=("US",), disk_gb=50)
    _, rig = _catalog(vast_offer(), query=query)
    assert rig.transport.bodies == [
        {
            "limit": 20,
            "type": "on-demand",
            "verified": {"eq": True},
            "rentable": {"eq": True},
            "rented": {"eq": False},
            "datacenter": {"eq": True},
            "reliability": {"gte": 0.98},
            "num_gpus": {"eq": 1},
            "gpu_ram": {"gte": 24000},
            "disk_space": {"gte": 50},
            "allocated_storage": 50,
            "geolocation": {"in": ["US"]},
            "gpu_name": {"in": ["RTX_4090"]},
            "order": [["dph_total", "asc"]],
        }
    ]
    assert not rig.transport.requests[0].mutating


def test_optional_filters_are_omitted():
    _, rig = _catalog(require_datacenter=False, require_verified=False)
    unset = {"verified", "datacenter", "gpu_ram", "geolocation", "gpu_name", "cpu_ram"}
    assert not unset & set(rig.transport.bodies[0])


def test_resource_floors_are_searched():
    profile = ResourceProfile(tier="vram_24", min_vcpus=8, min_memory_gb=32)
    reply = json_reply(200, {"offers": [vast_offer()]})
    rig = Rig(("POST", SEARCH, reply), one=spec(profile=profile))
    rig.adapter.quote(rig.spec, rig.binding)
    body = rig.transport.bodies[0]
    assert body["cpu_cores_effective"] == {"gte": 8} and body["cpu_ram"] == {"gte": 32000}


def test_catalog_rows():
    offers, _ = _catalog(vast_offer(id=2, dph_total=0.9), vast_offer(id=1))
    assert [offer.offer_id for offer in offers] == ["1", "2"]
    first = offers[0]
    assert (first.tier, first.vram_gb, first.vcpus, first.memory_gb) == ("vram_24", 24, 16, 64)
    assert (first.region, first.hourly_rate_usd) == ("Texas, US", "0.412")
    assert first.rate_basis == "vendor_offer_total_per_hour"


def test_spot_offers_are_listed_by_their_minimum_bid():
    offers, rig = _catalog(vast_offer(), query=CatalogQuery(pricing="spot"))
    body = rig.transport.bodies[0]
    assert body["type"] == "bid" and body["order"] == [["min_bid", "asc"]]
    assert (offers[0].pricing, offers[0].hourly_rate_usd) == ("spot", "0.2")
    assert offers[0].rate_basis == "vendor_min_bid_per_hour"


@pytest.mark.parametrize(
    ("settings", "trust"),
    [
        ({}, "verified_datacenter"),
        ({"require_datacenter": False}, "community"),
        ({"require_verified": False}, "community"),
    ],
)
def test_host_trust_needs_both_filters(settings, trust):
    assert _catalog(vast_offer(), **settings)[0][0].host_trust == trust


@pytest.mark.parametrize(
    "change",
    [
        {"dph_total": None},
        {"dph_total": "call"},
        {"id": "7001"},
        {"id": -1},
        {"gpu_ram": 6000},
        {"gpu_ram": None},
        {"num_gpus": 2},
        {"gpu_name": None},
    ],
)
def test_catalog_drops(change):
    assert _catalog(vast_offer(**change))[0] == ()


def test_the_vendor_filters_are_checked_again():
    query = CatalogQuery(vendor_gpu_id="RTX_4090")
    assert _catalog(vast_offer(gpu_name="RTX 3090"), query=query)[0] == ()
    query = CatalogQuery(tier="vram_24")
    assert _catalog(vast_offer(gpu_ram=81559), query=query)[0] == ()


# -- quote -------------------------------------------------------------------------------------


def test_the_quote_pins_the_cheapest_offer():
    quote = Rig().quote(vast_offer(id=9, dph_total=0.5), vast_offer())
    assert (quote.offer_id, quote.hourly_rate_usd) == ("7001", "0.412")
    # 900 s to provision + 3600 s to run + 600 s to stop, plus the operator's reserve.
    assert quote.billed_seconds_bound == 5100
    assert (quote.compute_cents, quote.storage_cents, quote.reserve_cents) == (59, 0, 25)
    assert quote.max_exposure_cents == 84
    assert quote.unmetered == ("network_transfer",)
    assert quote.deadline_enforcement == "caller_watchdog"


def test_offers_over_the_hourly_ceiling_are_refused_by_the_gate():
    rig = Rig(max_hourly_rate_cents=41)
    with pytest.raises(CapExceeded, match="hourly_rate_cap_exceeded"):
        rig.decide(rig.quote())


def test_an_unpriced_offer_is_an_unknown_rate():
    quote = Rig().quote(vast_offer(dph_total=None))
    assert quote.hourly_rate_usd is None and quote.max_exposure_cents is None


@pytest.mark.parametrize(
    ("settings", "profile", "code"),
    [
        ({"allowed_gpu_names": ["RTX_3090"]}, {}, "gpu_not_allowed"),
        ({"geolocations": ["US"]}, {"regions": ("DE",)}, "region_not_allowed"),
        ({}, {"regions": ("US-TX-3",)}, "region_unsupported"),
    ],
)
def test_quote_refusals(settings, profile, code):
    one = spec(profile=ResourceProfile(vendor_gpu_id="RTX_4090", **profile))
    rig = Rig(settings=settings, one=one)
    assert rig.fails(lambda: rig.adapter.quote(rig.spec, rig.binding)).code == code


def test_no_offer():
    rig = Rig(("POST", SEARCH, json_reply(200, {"offers": []})))
    error = rig.fails(lambda: rig.adapter.quote(rig.spec, rig.binding))
    assert (error.kind, error.code) == ("quota_capacity", "no_offer")


# -- operator opt-in ---------------------------------------------------------------------------


def test_an_entry_without_a_reserve_is_refused():
    with pytest.raises(ComputeVendorError, match="reserve_required"):
        Rig(reserve_cents=0)


def test_a_launch_needs_the_operators_watchdog_opt_in():
    rig = Rig(allow_caller_watchdog_deadline=False)
    assert rig.fails().code == "caller_watchdog_not_allowed"
    assert rig.transport.requests == []


@pytest.mark.parametrize(
    "settings",
    [
        {"geolocations": ["us"]},
        {"min_reliability": 0.5},
        {"max_offers": 0},
        {"require_verified": "no"},
        {"extra": 1},
    ],
)
def test_settings_are_strict(settings):
    with pytest.raises(ValidationError):
        VastSettings(**settings)


# -- create ------------------------------------------------------------------------------------


def test_the_create_request_is_exact():
    rig = Rig(one=spec("RTX_4090", env={"B": "2", "A": "x=1,y:/p"}))
    request = rig.adapter.build_launch_request(rig.spec, rig.binding, rig.quote())
    assert (request.method, request.path) == ("PUT", ASK)
    assert request.json_body == {
        "image": rig.spec.image,
        "label": f"tsr-{rig.binding.token}",
        "disk": 20,
        "runtype": "args",
        "args": ["echo", "hello"],
        "env": "-e A=x=1,y:/p -e B=2",
        "target_state": "running",
        "cancel_unavail": True,
    }


@pytest.mark.parametrize(
    "value", ["", "two words", "x -p 22:22", "'quoted'", "$(id)", "a\nb", "a;b", "x" * 4097]
)
def test_an_env_value_that_is_not_one_flag_word_is_refused(value):
    rig = Rig(one=spec("RTX_4090", env={"A": value}))
    assert rig.fails().code == "env_value_unrepresentable"
    assert rig.transport.requests == []


def test_an_entrypoint_override_is_refused():
    assert Rig(one=spec("RTX_4090", entrypoint=("/x",))).fails().code == (
        "entrypoint_override_unsupported"
    )


@pytest.mark.parametrize("offer_id", [None, "x", "1/../2", "0", "-1"])
def test_an_offer_id_must_be_an_integer(offer_id):
    rig = Rig()
    quote = replace(rig.quote(), offer_id=offer_id)
    call = lambda: rig.adapter.build_launch_request(rig.spec, rig.binding, quote)  # noqa: E731
    assert rig.fails(call).code == "external_id_invalid"


def test_create():
    rig = Rig(("PUT", ASK, CREATED))
    rig.transport._script.append(("GET", ONE, one_instance(rig.row(actual_status=None))))
    result = rig.launch()
    assert result.created and result.external_id == "501"
    assert result.observation.state == "provisioning"
    rig.transport.assert_done()


@pytest.mark.parametrize(
    ("reply", "kind", "code", "unknown"),
    [
        (json_reply(200, {"success": False}), "vendor_internal", "vendor_refused", True),
        (
            json_reply(200, {"success": False, "error": "no_funds", "msg": LEAK_TOKEN}),
            "vendor_internal",
            "no_funds",
            True,
        ),
        (json_reply(200, {"success": True}), "vendor_internal", "malformed_response", True),
        (
            json_reply(200, {"success": True, "new_contract": "501"}),
            "vendor_internal",
            "malformed_response",
            True,
        ),
        (
            json_reply(400, {"success": False, "error": "invalid_args", "msg": LEAK_TOKEN}),
            "invalid_request",
            "invalid_args",
            False,
        ),
        (json_reply(400, {"error": "invalid_price"}), "invalid_request", "invalid_price", False),
        (json_reply(404, {"error": "no_such_ask"}), "quota_capacity", "offer_gone", False),
        (json_reply(410, {}), "quota_capacity", "offer_gone", False),
        (
            VendorHttpResponse(429, {}, b"API requests too frequent"),
            "rate_limit",
            "rate_limited",
            False,
        ),
        (json_reply(500, {}), "vendor_internal", "server_error", True),
        (json_reply(405, {}), "vendor_internal", "unexpected_status", False),
    ],
)
def test_create_refusals(reply, kind, code, unknown):
    error = Rig(("PUT", ASK, reply)).fails()
    assert (error.kind, error.code, error.effect_unknown) == (kind, code, unknown)
    assert error.retry_after_seconds is None


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"dph_total": 0.413}, "launched_rate_above_quote"),
        ({"dph_total": None}, "launched_rate_above_quote"),
        ({"label": "other"}, "launch_echo_mismatch"),
        ({"label": None}, "launch_echo_mismatch"),
    ],
)
def test_an_instance_that_differs_from_the_quote_is_destroyed(change, code):
    rig = Rig(("PUT", ASK, CREATED))
    rig.transport._script += [
        ("GET", ONE, one_instance(rig.row(**change))),
        ("DELETE", ONE, DONE),
    ]
    error = rig.fails()
    assert (error.code, error.external_id, error.effect_unknown) == (code, "501", False)


def test_an_instance_that_cannot_be_checked_is_destroyed():
    unreadable = ("GET", ONE, ScriptedFailure(500))
    error = Rig(("PUT", ASK, CREATED), unreadable, ("DELETE", ONE, DONE)).fails()
    assert error.code == "server_error" and not error.effect_unknown
    failed = ("DELETE", ONE, ScriptedFailure(500))
    error = Rig(("PUT", ASK, CREATED), unreadable, failed).fails()
    assert error.effect_unknown and error.external_id == "501"


@pytest.mark.parametrize(
    ("lists", "gone"),
    [
        (["empty", "empty"], True),
        (["row"], False),  # by id: the delete came before the instance was visible
        (["empty", "row"], False),
        (["empty", ScriptedFailure(500)], False),
        ([ScriptedFailure(500)], False),
    ],
)
def test_a_404_on_the_rollback_delete_is_not_yet_a_removal(lists, gone):
    rig = Rig(("PUT", ASK, CREATED))
    replies = {"empty": EMPTY, "row": json_reply(200, vast_list(rig.row()))}
    rig.transport._script += [
        ("GET", ONE, one_instance(rig.row(dph_total=9.99))),
        ("DELETE", ONE, json_reply(404, {"success": False, "error": "no_such_instance"})),
        *(("GET", LIST, replies[item] if isinstance(item, str) else item) for item in lists),
    ]
    if lists == ["row"]:
        rig.transport._script.append(("GET", LIST, EMPTY))
    error = rig.fails()
    assert (error.code, error.external_id) == ("launched_rate_above_quote", "501")
    assert error.effect_unknown is not gone


# -- observe -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("actual", "intended", "state", "termination"),
    [
        (None, "running", "provisioning", None),
        ("loading", "running", "provisioning", None),
        ("created", "running", "provisioning", None),
        ("scheduling", "running", "provisioning", None),
        ("running", "running", "running", None),
        ("running", "stopped", "running", None),
        ("stopping", "stopped", "stopping", None),
        ("exited", "stopped", "exited", Termination("stopped")),
        ("stopped", "stopped", "exited", Termination("stopped")),
        ("exited", "running", "exited", Termination("unknown")),
        ("offline", "running", "failed", Termination("vendor_failure")),
        ("unknown", "running", "unknown", None),
        ("rebooting", "running", "unknown", None),
        (None, "stopped", "unknown", None),
        ({"odd": 1}, "running", "unknown", None),
    ],
)
def test_observe(actual, intended, state, termination):
    row = vast_instance(actual_status=actual, intended_status=intended)
    found = Rig(("GET", ONE, one_instance(row))).adapter.observe("501")
    assert (found.state, found.termination) == (state, termination)
    assert found.cost.billing_active is True


def test_observe_keeps_no_environment_or_connection_detail():
    found = Rig(("GET", ONE, one_instance(vast_instance()))).adapter.observe("501")
    text = repr(found) + json.dumps(found.to_json())
    for hidden in (LEAK_ENV, LEAK_TOKEN, "ssh", "jupyter", "onstart", "status_msg"):
        assert hidden not in text


@pytest.mark.parametrize(
    "first",
    [one_instance(None), one_instance({}), json_reply(404, {"msg": "gone"}), json_reply(200, {})],
)
def test_a_missing_instance_is_confirmed_by_the_list(first):
    rig = Rig(("GET", ONE, first), ("GET", LIST, EMPTY))
    found = rig.adapter.observe("501")
    assert (found.state, found.cost.billing_active) == ("terminated", False)
    assert json.loads(dict(rig.transport.requests[1].query)["select_filters"]) == {
        "id": {"eq": 501}
    }
    listed = json_reply(200, vast_list(vast_instance()))
    assert Rig(("GET", ONE, first), ("GET", LIST, listed)).adapter.observe("501").state == (
        "running"
    )


def test_cost():
    rig = Rig(("GET", ONE, one_instance(vast_instance())))
    rig.clock.advance(1800)
    cost = rig.adapter.observe("501").cost
    assert (cost.runtime_seconds, cost.estimated_cents) == (1800, 21)
    row = vast_instance(start_date=None)
    assert Rig(("GET", ONE, one_instance(row))).adapter.observe("501").cost.runtime_seconds == 12


@pytest.mark.parametrize("bad", ["", "abc", "1/2", "0", "-5", None, "1" * 19])
def test_an_instance_id_must_be_an_integer(bad):
    rig = Rig()
    for method in (rig.adapter.observe, rig.adapter.stop, rig.adapter.cleanup):
        assert rig.fails(lambda method=method: method(bad)).code == "external_id_invalid"


# -- list --------------------------------------------------------------------------------------


def test_find_filters_by_label():
    rig = Rig()
    name = rig.binding.workload_name
    rig.transport._script.append(("GET", LIST, json_reply(200, vast_list(rig.row()))))
    assert [item.external_id for item in rig.adapter.find(name)] == ["501"]
    query = dict(rig.transport.requests[0].query)
    assert query["limit"] == "25"
    assert json.loads(query["select_filters"]) == {"label": {"eq": name}}
    assert "extra_env" not in query["select_cols"] and "dph_total" in query["select_cols"]


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (vast_list(vast_instance(label="someone else")), "filter_not_applied"),
        (vast_list(next_token="more"), "list_truncated"),
        ({"success": True}, "malformed_response"),
        ({"success": True, "instances": [{"label": "tsr-x"}]}, "malformed_response"),
        ({"success": False, "error": "auth_error"}, "auth_error"),
    ],
)
def test_a_list_that_proves_nothing_is_refused(body, code):
    rig = Rig(("GET", LIST, json_reply(200, body)))
    assert rig.fails(lambda: rig.adapter.find("tsr-x")).code == code


# -- stop and destroy --------------------------------------------------------------------------


STOPPED = one_instance(vast_instance(actual_status="exited", intended_status="stopped"))
RUNNING = one_instance(vast_instance())
EXITED = one_instance(vast_instance(actual_status="exited"))
MISSING = json_reply(404, {"success": False, "error": "no_such_instance"})


@pytest.mark.parametrize(
    ("script", "basis", "state"),
    [
        ([("GET", RUNNING), ("PUT", DONE), ("GET", STOPPED)], "stopped", "exited"),
        # The container is gone but the vendor would still run it: tell it to stop.
        ([("GET", EXITED), ("PUT", DONE), ("GET", STOPPED)], "stopped", "exited"),
        ([("GET", STOPPED)], "already_stopped", "exited"),
        ([("GET", RUNNING), ("PUT", MISSING)], "absent", "terminated"),
        ([("GET", ScriptedFailure(500)), ("PUT", DONE), ("GET", STOPPED)], "stopped", "exited"),
        ([("GET", RUNNING), ("PUT", DONE), ("GET", ScriptedFailure(500))], "stopped", "stopping"),
    ],
)
def test_stop(script, basis, state):
    rig = Rig(*[(method, ONE, reply) for method, reply in script])
    result = rig.adapter.stop("501")
    assert (result.basis, result.state) == (basis, state)
    rig.transport.assert_done()


def test_stop_refused():
    refused = json_reply(200, {"success": False, "error": "busy", "msg": LEAK_TOKEN})
    rig = Rig(("GET", ONE, RUNNING), ("PUT", ONE, refused))
    error = rig.fails(lambda: rig.adapter.stop("501"))
    assert error.code == "busy" and error.effect_unknown


def test_destroy():
    assert Rig(("DELETE", ONE, DONE)).adapter.cleanup("501").basis == "deleted"
    assert Rig(("DELETE", ONE, MISSING)).adapter.cleanup("501").basis == "already_absent"
    for reply, code in (
        (json_reply(200, {"success": False}), "vendor_refused"),
        (json_reply(200, {}), "malformed_response"),
    ):
        rig = Rig(("DELETE", ONE, reply))
        assert rig.fails(lambda rig=rig: rig.adapter.cleanup("501")).code == code


def test_settlement_needs_both_lists_empty():
    row = json_reply(200, vast_list(vast_instance(label="tsr-x")))
    for replies, settled in (
        ([EMPTY, EMPTY], True),
        ([row, EMPTY], False),
        ([EMPTY, row], False),
        ([EMPTY, ScriptedFailure(500)], False),
    ):
        rig = Rig(*[("GET", LIST, reply) for reply in replies])
        assert rig.adapter.confirm_settled("501", "tsr-x").settled is settled
        rig.transport.assert_done()


@pytest.mark.parametrize(
    ("reply", "kind", "code"),
    [
        (
            json_reply(401, {"success": False, "error": "auth_error", "msg": LEAK_TOKEN}),
            "auth",
            "credential_rejected",
        ),
        (json_reply(400, {"msg": LEAK_TOKEN}), "invalid_request", "request_rejected"),
        (json_reply(400, {"error": LEAK_TOKEN}), "invalid_request", "request_rejected"),
        (json_reply(403, {"detail": LEAK_TOKEN}), "auth", "forbidden"),
        (VendorHttpResponse(429, {}, LEAK_TOKEN.encode()), "rate_limit", "rate_limited"),
    ],
)
def test_every_error_body_shape_gives_a_closed_code(reply, kind, code):
    rig = Rig(("GET", LIST, reply))
    error = rig.fails(rig.adapter.check_credential)
    assert (error.kind, error.code) == (kind, code)
