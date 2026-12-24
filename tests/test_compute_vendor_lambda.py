"""Lambda Cloud adapter against scripted responses. No request leaves the process."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from compute_vendor_payloads import (
    AMPLE,
    LAMBDA_GPU,
    LEAK_ENV,
    LEAK_TOKEN,
    credential,
    lambda_error,
    lambda_instance,
    lambda_kind,
    lambda_list,
    lambda_types,
    limits,
    spec,
)
from pydantic import ValidationError

from tessera_control.compute_vendor_errors import ComputeVendorError
from tessera_control.compute_vendor_fixture import (
    ManualClock,
    ScriptedFailure,
    ScriptedVendorTransport,
    json_reply,
)
from tessera_control.compute_vendor_http import VendorHttpResponse
from tessera_control.compute_vendor_lambda import (
    VERIFY_PAUSES_SECONDS,
    LambdaAdapter,
    LambdaSettings,
)
from tessera_control.compute_vendor_money import enforce_caps
from tessera_control.compute_vendor_ops import bind_launch
from tessera_control.compute_vendors import CatalogQuery, ResourceProfile, Termination

TYPES = "/api/v1/instance-types"
LIST = "/api/v1/instances"
ONE = "/api/v1/instances/inst1"
LAUNCH = "/api/v1/instance-operations/launch"
TERMINATE = "/api/v1/instance-operations/terminate"
CREATED = json_reply(200, {"data": {"instance_ids": ["inst1"]}})
EMPTY = json_reply(200, lambda_list())
GONE = lambda_error(404, "global/object-does-not-exist")
KEYS = {"ssh_key_names": ["team-key"]}


def one_instance(**changes):
    return json_reply(200, {"data": lambda_instance(**changes)})


def terminated(status="terminating"):
    return json_reply(200, {"data": {"terminated_instances": [lambda_instance(status=status)]}})


class Rig:
    def __init__(self, *script, settings=None, one=None, **bounds):
        self.clock = ManualClock()
        self.limits = limits(**({"allow_caller_watchdog_deadline": True} | bounds))
        self.settings = LambdaSettings(**(KEYS if settings is None else settings))
        self.spec = one or spec(LAMBDA_GPU)
        self.binding = bind_launch("lambda", "attempt", 0, self.spec, now=self.clock.now())
        self.transport = ScriptedVendorTransport(script)
        self.adapter = self._open(self.transport)

    def _open(self, transport):
        return LambdaAdapter.open(
            settings=self.settings,
            credential=credential(),
            transport=transport,
            limits=self.limits,
            clock=self.clock.now,
            sleep=self.clock.sleep,
        )

    def quote(self, *rows):
        reply = json_reply(200, lambda_types(*rows))
        adapter = self._open(ScriptedVendorTransport([("GET", TYPES, reply)]))
        return adapter.quote(self.spec, self.binding)

    def named(self, **changes):
        return one_instance(**({"name": self.binding.workload_name} | changes))

    def then(self, *script):
        self.transport._script += script
        return self

    def launch(self):
        quote = self.quote()
        decision = enforce_caps(quote, AMPLE, self.limits, self.spec, self.clock.now())
        return self.adapter.launch(self.spec, self.binding, quote, decision)

    def fails(self, call=None):
        with pytest.raises(ComputeVendorError) as caught:
            (call or self.launch)()
        self.transport.assert_done()
        error = caught.value
        assert LEAK_TOKEN not in str(error) + repr(vars(error)) + json.dumps(error.to_json())
        return error


# -- catalog -----------------------------------------------------------------------------------


def catalog(*rows, query=None, settings=None):
    rig = Rig(("GET", TYPES, json_reply(200, lambda_types(*rows))), settings=settings)
    return rig.adapter.catalog(query or CatalogQuery())


def test_one_row_per_region_with_exact_prices():
    offers = catalog((lambda_kind(price_cents_per_hour=129), ("us-west-1", "us-east-1")))
    assert [offer.offer_id for offer in offers] == [
        "us-east-1/gpu_1x_a10",
        "us-west-1/gpu_1x_a10",
    ]
    first = offers[0]
    assert (first.hourly_rate_usd, first.rate_basis) == ("1.29", "instance_type_list")
    assert (first.tier, first.vram_gb, first.vcpus, first.memory_gb) == ("vram_24", 24, 30, 200)
    assert (first.region, first.availability, first.host_trust) == (
        "us-east-1",
        "available",
        "vendor_managed",
    )


def test_no_capacity_is_one_unavailable_row():
    (offer,) = catalog((lambda_kind(), ()))
    assert (offer.region, offer.availability) == (None, "unavailable")
    query = CatalogQuery(regions=("eu-central-1",))
    assert [offer.availability for offer in catalog(query=query)] == ["unavailable"]


def test_the_catalog_filters():
    big = lambda_kind(
        "gpu_8x_h100_sxm5",
        description="8x H100 (80 GB SXM5)",
        gpu_description="H100 (80 GB SXM5)",
        specs={"vcpus": 208, "memory_gib": 1800, "storage_gib": 22000, "gpus": 8},
    )
    rows = ((lambda_kind(), ("us-east-1",)), (big, ("us-east-1",)))
    assert [offer.vendor_gpu_id for offer in catalog(*rows)] == [LAMBDA_GPU]
    (eight,) = catalog(*rows, query=CatalogQuery(gpu_count=8, tier="vram_80"))
    assert eight.vendor_gpu_id == "gpu_8x_h100_sxm5"
    assert catalog(*rows, query=CatalogQuery(tier="vram_80")) == ()
    assert catalog(*rows, query=CatalogQuery(vendor_gpu_id="other")) == ()
    regional = catalog(settings=KEYS | {"region_name": "us-west-1"})
    assert [offer.region for offer in regional] == ["us-west-1"]


def test_there_is_no_spot_market():
    rig = Rig()
    assert rig.adapter.catalog(CatalogQuery(pricing="spot")) == ()
    assert rig.transport.requests == []


@pytest.mark.parametrize(
    ("name", "vram"),
    [
        ("gpu_1x_h100_pcie", 80),
        ("gpu_1x_a100_sxm4", 40),
        ("gpu_1x_a100", 40),
        ("gpu_1x_a100_80gb_sxm4", 80),
        ("gpu_1x_a10", 24),
        ("gpu_1x_a6000", 48),
        ("gpu_1x_gh200", 96),
        ("gpu_1x_a1000", None),
        ("gpu_1x_x900", None),
        ("cpu_4x_general", None),
    ],
)
def test_memory_from_the_type_name(name, vram):
    kind = lambda_kind(name, description="A machine", gpu_description="N/A")
    assert [offer.vram_gb for offer in catalog((kind, ("us-east-1",)))] == (
        [] if vram is None else [vram]
    )


def test_a_stated_memory_comes_before_the_name():
    kind = lambda_kind("gpu_1x_x900", gpu_description="X900 (32 GB)")
    assert catalog((kind, ("us-east-1",)))[0].tier == "vram_32"


@pytest.mark.parametrize("cents", [None, "75", 75.5, 0, -1, True, 10**12])
def test_a_price_that_is_not_whole_cents_is_unknown(cents):
    quote = Rig().quote((lambda_kind(price_cents_per_hour=cents), ("us-east-1",)))
    assert quote.hourly_rate_usd is None and quote.max_exposure_cents is None


@pytest.mark.parametrize("body", [{}, {"data": []}, {"data": {"a": 1}}])
def test_a_malformed_catalog(body):
    rig = Rig(("GET", TYPES, json_reply(200, body)))
    assert rig.fails(rig.adapter.check_credential).code == "malformed_response"


# -- quote -------------------------------------------------------------------------------------


def test_the_quote():
    quote = Rig().quote()
    assert (quote.offer_id, quote.hourly_rate_usd) == ("us-east-1/gpu_1x_a10", "0.75")
    # 900 s to provision + 3600 s to run + 600 s to terminate.
    assert quote.billed_seconds_bound == 5100
    assert (quote.compute_cents, quote.storage_cents, quote.max_exposure_cents) == (107, 0, 107)
    assert quote.deadline_enforcement == "caller_watchdog"


def test_a_tier_takes_the_cheapest_in_stock():
    rig = Rig(one=spec(profile=ResourceProfile(tier="vram_24")))
    cheap = lambda_kind("gpu_1x_rtx6000", gpu_description="(24 GB)", price_cents_per_hour=50)
    dear = (lambda_kind(), ("us-east-1",))
    assert rig.quote(dear, (cheap, ())).vendor_gpu_id == LAMBDA_GPU
    assert rig.quote(dear, (cheap, ("us-west-1",))).vendor_gpu_id == "gpu_1x_rtx6000"


@pytest.mark.parametrize(
    ("profile", "code"),
    [
        ({"regions": ("eu-central-1",)}, "no_capacity"),
        ({"gpu_count": 2}, "no_offer"),
        ({"disk_gb": 2000}, "no_offer"),
        ({"min_vcpus": 31}, "no_offer"),
        ({"min_memory_gb": 201}, "no_offer"),
        ({"regions": ("US-EAST",)}, "region_unsupported"),
        ({"pricing": "spot"}, "pricing_unsupported"),
    ],
)
def test_quote_refusals(profile, code):
    rig = Rig(one=spec(profile=ResourceProfile(vendor_gpu_id=LAMBDA_GPU, **profile)))
    with pytest.raises(ComputeVendorError) as caught:
        rig.quote()
    assert caught.value.code == code


# -- settings ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "settings",
    [
        {"ssh_key_names": "team-key"},
        {"ssh_key_names": [""]},
        {"ssh_key_names": ["cl\u00e9"]},
        {"ssh_key_names": [1]},
        {"ssh_key_names": ["k"] * 17},
        {"file_system_names": [None]},
        {"region_name": "US East"},
        {"extra": 1},
    ],
)
def test_settings_are_strict(settings):
    with pytest.raises(ValidationError):
        LambdaSettings(**settings)


def test_only_a_launch_needs_a_key_name():
    rig = Rig(("GET", LIST, EMPTY), settings={})
    assert rig.adapter.find("tsr-x") == ()
    assert rig.fails().code == "ssh_key_names_required"
    assert not any(item.mutating for item in rig.transport.requests)


# -- launch ------------------------------------------------------------------------------------


def test_the_launch_request_is_exact():
    one = spec(LAMBDA_GPU, env={"B": "it's", "A": "x y"}, entrypoint=("/run", "-v"))
    rig = Rig(settings=KEYS | {"file_system_names": ["data"]}, one=one)
    request = rig.adapter.build_launch_request(rig.spec, rig.binding, rig.quote())
    assert (request.method, request.path) == ("POST", LAUNCH)
    body = dict(request.json_body)
    header, _, document = body.pop("user_data").partition("\n")
    assert body == {
        "region_name": "us-east-1",
        "instance_type_name": LAMBDA_GPU,
        "ssh_key_names": ["team-key"],
        "file_system_names": ["data"],
        "quantity": 1,
        "name": rig.binding.workload_name,
    }
    assert header == "#cloud-config"
    assert json.loads(document) == {
        "runcmd": [
            [
                *("docker", "run", "--name", rig.binding.workload_name, "--gpus", "all"),
                *("--restart", "no", "-e", "A=x y", "-e", "B=it's", "--entrypoint", "/run"),
                *(one.image, "-v", "echo", "hello"),
            ]
        ]
    }
    assert "it's" not in repr(request)


def test_user_data_that_cannot_be_written_is_refused():
    for env in ({"A": "\U0001f600"}, {f"A{i}": "\u00e9" * 4000 for i in range(60)}):
        rig = Rig(one=spec(LAMBDA_GPU, env=env))
        assert rig.fails().code == "user_data_unrepresentable"


@pytest.mark.parametrize(
    "changes",
    [{"env": {"A": "a\x7fb"}}, {"command": ("echo", "\x7f")}, {"entrypoint": ("/r\x7f",)}],
)
def test_a_del_character_is_refused(changes):
    # JSON leaves it as it is, and YAML does not allow it.
    rig = Rig(one=spec(LAMBDA_GPU, **changes))
    error = rig.fails()
    assert (error.kind, error.code) == ("invalid_request", "user_data_unrepresentable")


@pytest.mark.parametrize("offer_id", [None, LAMBDA_GPU, "us-east-1/other", "../x/gpu_1x_a10"])
def test_an_offer_must_name_its_region_and_type(offer_id):
    rig = Rig()
    quote = replace(rig.quote(), offer_id=offer_id)
    call = lambda: rig.adapter.build_launch_request(rig.spec, rig.binding, quote)  # noqa: E731
    assert rig.fails(call).code == "offer_id_invalid"


def test_launch():
    rig = Rig(("POST", LAUNCH, CREATED))
    rig.then(("GET", ONE, rig.named(status="booting", first_healthy=None)))
    result = rig.launch()
    assert result.created and result.external_id == "inst1"
    assert result.observation.state == "provisioning"
    # Nothing says since when it bills, so nothing is estimated.
    assert result.observation.cost.estimated_cents is None
    assert result.observation.cost.billing_active is True
    rig.transport.assert_done()


def test_a_long_type_name_is_still_recognized():
    """``raw_status`` masks long words; the comparison must not take that for a difference."""
    kind = lambda_kind("gpu_1x_a10_with_a_very_long_name")
    rig = Rig(("POST", LAUNCH, CREATED), one=spec(kind["name"]))
    rig.then(("GET", ONE, rig.named(instance_type=kind)))
    quote = rig.quote((kind, ("us-east-1",)))
    decision = enforce_caps(quote, AMPLE, rig.limits, rig.spec, rig.clock.now())
    assert rig.adapter.launch(rig.spec, rig.binding, quote, decision).created


@pytest.mark.parametrize(
    ("reply", "kind", "code", "unknown"),
    [
        (
            lambda_error(400, "instance-operations/launch/insufficient-capacity"),
            "quota_capacity",
            "insufficient_capacity",
            False,
        ),
        (
            lambda_error(400, "instance-operations/launch/quota-exceeded"),
            "quota_capacity",
            "quota_exceeded",
            False,
        ),
        (lambda_error(400, "global/quota-exceeded"), "quota_capacity", "quota_exceeded", False),
        (
            lambda_error(400, "global/invalid-parameters"),
            "invalid_request",
            "invalid_parameters",
            False,
        ),
        (lambda_error(400, "global/unheard-of"), "invalid_request", "request_rejected", False),
        (lambda_error(400, LEAK_TOKEN), "invalid_request", "request_rejected", False),
        (lambda_error(404, "global/object-does-not-exist"), "not_found", "not_found", False),
        (lambda_error(409, "global/internal-error"), "vendor_internal", "server_error", True),
        # A server error stays one, whatever its body claims.
        (lambda_error(500, "global/quota-exceeded"), "vendor_internal", "server_error", True),
        (json_reply(200, {"data": {}}), "vendor_internal", "malformed_response", True),
        (
            json_reply(200, {"data": {"instance_ids": []}}),
            "vendor_internal",
            "malformed_response",
            True,
        ),
        (
            json_reply(200, {"data": {"instance_ids": ["a", "b"]}}),
            "vendor_internal",
            "malformed_response",
            True,
        ),
        (
            json_reply(200, {"data": {"instance_ids": ["../x"]}}),
            "vendor_internal",
            "malformed_response",
            True,
        ),
    ],
)
def test_launch_refusals(reply, kind, code, unknown):
    error = Rig(("POST", LAUNCH, reply)).fails()
    assert (error.kind, error.code, error.effect_unknown) == (kind, code, unknown)


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"instance_type": lambda_kind(price_cents_per_hour=76)}, "launched_rate_above_quote"),
        ({"instance_type": None}, "launched_rate_above_quote"),
        ({"instance_type": lambda_kind("gpu_1x_other")}, "launch_echo_mismatch"),
        ({"name": "other"}, "launch_echo_mismatch"),
        ({"name": None}, "launch_echo_mismatch"),
    ],
)
def test_a_machine_that_differs_from_the_quote_is_terminated(change, code):
    rig = Rig(("POST", LAUNCH, CREATED))
    rig.then(
        ("GET", ONE, rig.named(**change)),
        ("POST", TERMINATE, terminated()),
        ("GET", ONE, GONE),
        ("GET", LIST, EMPTY),
    )
    error = rig.fails()
    assert (error.code, error.external_id, error.effect_unknown) == (code, "inst1", False)


@pytest.mark.parametrize(
    "rollback",
    [
        [("POST", TERMINATE, ScriptedFailure(500))],
        # Still going down: it bills until it is gone.
        [
            ("POST", TERMINATE, terminated()),
            ("GET", ONE, one_instance(status="terminating")),
            ("GET", LIST, json_reply(200, lambda_list(lambda_instance(status="terminating")))),
        ],
        # Unknown to the vendor: it may only not be visible yet, so no read can prove it gone.
        [("POST", TERMINATE, GONE)],
        [("POST", TERMINATE, terminated()), ("GET", ONE, ScriptedFailure(500))],
    ],
)
def test_an_unproved_rollback_is_an_unknown_effect(rollback):
    unreadable = [("GET", ONE, ScriptedFailure(500))] * (len(VERIFY_PAUSES_SECONDS) + 1)
    rig = Rig(("POST", LAUNCH, CREATED), *unreadable, *rollback)
    error = rig.fails()
    assert (error.code, error.external_id) == ("server_error", "inst1")
    assert error.effect_unknown
    assert rig.clock.sleeps == list(VERIFY_PAUSES_SECONDS)


LIMITED = lambda_error(429, "global/rate-limited")


@pytest.mark.parametrize(
    ("replies", "sleeps"),
    [
        ([LIMITED], [2]),
        ([LIMITED, ScriptedFailure(503), LIMITED], [2, 4, 8]),
        ([lambda_error(429, "global/rate-limited", {"retry-after": "12"})], [12]),
        ([lambda_error(429, "global/rate-limited", {"retry-after": "900"})], [30]),
        ([GONE], [2]),  # not visible yet
    ],
)
def test_a_passing_failure_after_the_launch_does_not_terminate_a_good_machine(replies, sleeps):
    rig = Rig(("POST", LAUNCH, CREATED), *(("GET", ONE, reply) for reply in replies))
    rig.then(("GET", ONE, rig.named(status="booting")))
    assert rig.launch().created
    assert rig.clock.sleeps == sleeps
    assert [item.operation for item in rig.transport.requests if item.mutating] == [
        "launch_instance"
    ]
    rig.transport.assert_done()


def test_a_machine_that_never_becomes_visible_is_not_reported_gone():
    unseen = [("GET", ONE, GONE)] * (len(VERIFY_PAUSES_SECONDS) + 1)
    error = Rig(("POST", LAUNCH, CREATED), *unseen, ("POST", TERMINATE, GONE)).fails()
    assert (error.code, error.external_id) == ("launched_not_visible", "inst1")
    assert error.effect_unknown


def test_a_lasting_failure_after_the_launch_is_not_repeated():
    rig = Rig(("POST", LAUNCH, CREATED), ("GET", ONE, ScriptedFailure(401)))
    rig.then(("POST", TERMINATE, ScriptedFailure(401)))
    assert rig.fails().code == "credential_rejected"
    assert rig.clock.sleeps == []


def test_the_api_origin_is_the_current_one():
    assert LambdaAdapter.manifest.api_origin == "https://cloud.lambda.com"


# -- observe -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "state", "termination"),
    [
        ("booting", "provisioning", None),
        ("active", "running", None),
        ("unhealthy", "running", None),  # still allocated, still billed
        ("terminating", "stopping", None),
        ("terminated", "terminated", Termination("stopped")),
        ("preempted", "unknown", None),
        ("rebuilding", "unknown", None),
        (None, "unknown", None),
        ({"odd": 1}, "unknown", None),
    ],
)
def test_observe(status, state, termination):
    found = Rig(("GET", ONE, one_instance(status=status))).adapter.observe("inst1")
    assert (found.state, found.termination) == (state, termination)
    assert found.cost.billing_active is (state != "terminated")


def test_an_unhealthy_machine_still_counts_its_cost():
    rig = Rig(("GET", ONE, one_instance(status="unhealthy")))
    rig.clock.advance(1800)
    found = rig.adapter.observe("inst1")
    assert (found.vendor_state, found.cost.billing_active) == ("unhealthy", True)
    assert found.cost.estimated_cents == 38


def test_observe_keeps_no_connection_detail():
    found = Rig(("GET", ONE, one_instance())).adapter.observe("inst1")
    text = repr(found) + json.dumps(found.to_json())
    for hidden in (LEAK_ENV, LEAK_TOKEN, "jupyter", "198.51.100.2", "team-key", "user_data"):
        assert hidden not in text
    assert found.raw_status["instance_type.price_cents_per_hour"] == 75


def test_an_absent_machine():
    found = Rig(("GET", ONE, GONE)).adapter.observe("inst1")
    assert (found.state, found.vendor_state) == ("terminated", "absent")
    rig = Rig(("GET", ONE, one_instance(id="other")))
    assert rig.fails(lambda: rig.adapter.observe("inst1")).code == "malformed_response"


def test_cost():
    rig = Rig(("GET", ONE, one_instance()))
    rig.clock.advance(1800)
    cost = rig.adapter.observe("inst1").cost
    assert (cost.runtime_seconds, cost.estimated_cents, cost.final) == (1800, 38, False)


@pytest.mark.parametrize("bad", ["", "a/b", "..", None, "x" * 65])
def test_an_instance_id_is_checked(bad):
    rig = Rig()
    for method in (rig.adapter.observe, rig.adapter.stop, rig.adapter.cleanup):
        assert rig.fails(lambda method=method: method(bad)).code == "external_id_invalid"


def test_find_by_name():
    rows = [
        lambda_instance(id="a", name="tsr-x"),
        lambda_instance(id="b", name="tsr-x", status="terminated"),
        lambda_instance(id="c", name="tsr-y"),
        lambda_instance(id="d", name=None),
    ]
    rig = Rig(("GET", LIST, json_reply(200, lambda_list(*rows))))
    assert [item.external_id for item in rig.adapter.find("tsr-x")] == ["a"]


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (lambda_list(page_token="more"), "list_truncated"),
        ({"data": {}}, "malformed_response"),
        ({"data": [{"name": "tsr-x"}]}, "malformed_response"),
    ],
)
def test_a_list_that_proves_nothing_is_refused(body, code):
    rig = Rig(("GET", LIST, json_reply(200, body)))
    assert rig.fails(lambda: rig.adapter.find("tsr-x")).code == code


# -- stop and terminate ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("script", "basis", "state"),
    [
        ([("GET", ONE, one_instance()), ("POST", TERMINATE, terminated())], "stopped", "stopping"),
        ([("GET", ONE, one_instance(status="terminating"))], "already_stopped", "stopping"),
        ([("GET", ONE, one_instance(status="terminated"))], "already_stopped", "terminated"),
        ([("GET", ONE, GONE)], "absent", "terminated"),
        ([("GET", ONE, one_instance()), ("POST", TERMINATE, GONE)], "absent", "terminated"),
        # Unreadable is no reason to leave it running.
        (
            [("GET", ONE, ScriptedFailure(500)), ("POST", TERMINATE, terminated())],
            "stopped",
            "stopping",
        ),
    ],
)
def test_stop_terminates(script, basis, state):
    rig = Rig(*script)
    result = rig.adapter.stop("inst1")
    assert (result.basis, result.state) == (basis, state)
    rig.transport.assert_done()


def test_cleanup():
    assert Rig(("POST", TERMINATE, terminated())).adapter.cleanup("inst1").basis == "deleted"
    assert Rig(("POST", TERMINATE, GONE)).adapter.cleanup("inst1").basis == "already_absent"
    for body in ({}, {"data": {"terminated_instances": []}}):
        rig = Rig(("POST", TERMINATE, json_reply(200, body)))
        error = rig.fails(lambda rig=rig: rig.adapter.cleanup("inst1"))
        assert error.code == "malformed_response" and error.effect_unknown


def test_settlement_needs_both_reads():
    def listed(**changes):
        return json_reply(200, lambda_list(lambda_instance(**changes)))

    for replies, settled in (
        ([GONE, EMPTY], True),
        ([one_instance(status="terminated"), listed(status="terminated")], True),
        ([one_instance(status="terminating"), EMPTY], False),
        ([GONE, listed(name="other")], False),  # still listed by id
        ([GONE, listed(id="inst2", name="tsr-x")], False),  # a duplicate by name
        ([GONE, listed(id="inst2", name="other")], True),
        ([GONE, ScriptedFailure(500)], False),
    ):
        first, second = replies
        rig = Rig(("GET", ONE, first), ("GET", LIST, second))
        assert rig.adapter.confirm_settled("inst1", "tsr-x").settled is settled
        rig.transport.assert_done()


# -- errors ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "kind", "code", "after"),
    [
        (lambda_error(401, "global/invalid-api-key"), "auth", "credential_rejected", None),
        (lambda_error(403, "global/account-inactive"), "auth", "account_inactive", None),
        (lambda_error(403, "global/forbidden"), "auth", "forbidden", None),
        (
            lambda_error(429, "global/rate-limited", {"retry-after": "12"}),
            "rate_limit",
            "rate_limited",
            12,
        ),
        (
            lambda_error(429, "global/rate-limit-exceeded", {"retry-after": "99999"}),
            "rate_limit",
            "rate_limited",
            None,
        ),
        (
            lambda_error(503, "provider/internal-unavailable"),
            "vendor_internal",
            "server_error",
            None,
        ),
        (
            VendorHttpResponse(400, {}, LEAK_TOKEN.encode()),
            "invalid_request",
            "request_rejected",
            None,
        ),
        (json_reply(400, {"error": LEAK_TOKEN}), "invalid_request", "request_rejected", None),
        (json_reply(400, {"error": {"code": [1]}}), "invalid_request", "request_rejected", None),
    ],
)
def test_errors_are_closed_codes(reply, kind, code, after):
    rig = Rig(("GET", TYPES, reply))
    error = rig.fails(rig.adapter.check_credential)
    assert (error.kind, error.code, error.retry_after_seconds) == (kind, code, after)
    assert not error.effect_unknown
