"""RunPod adapter against scripted v2 responses. No request leaves the process."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta

import pytest
from compute_vendor_payloads import (
    AMPLE,
    LEAK_ENV,
    LEAK_TOKEN,
    RUNPOD_GPU,
    credential,
    limits,
    problem,
    runpod_data_centers,
    runpod_gpu,
    runpod_list,
    runpod_pod,
    spec,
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
from tessera_control.compute_vendor_runpod import RunPodAdapter, RunPodSettings
from tessera_control.compute_vendors import CatalogQuery, ResourceProfile, Termination

POD = "/v2/pods/pod1abc"
GONE = VendorHttpResponse(204, {}, b"")


class Rig:
    """One adapter over a strict script, with a quote and a cap decision ready to use."""

    def __init__(self, *script, settings=None, one=None):
        self.clock = ManualClock()
        self.limits = limits()
        self.settings = RunPodSettings(**(settings or {}))
        self.spec = one or spec()
        self.binding = bind_launch("runpod", "attempt", 0, self.spec, now=self.clock.now())
        self.transport = ScriptedVendorTransport(script)
        self.adapter = self._open(self.transport)

    def _open(self, transport):
        return RunPodAdapter.open(
            settings=self.settings,
            credential=credential(),
            transport=transport,
            limits=self.limits,
            clock=self.clock.now,
        )

    def pricing(self, *gpus, disk=0.1):
        return [
            ("GET", "/v2/catalog/gpus", json_reply(200, {"gpus": list(gpus or [runpod_gpu()])})),
            ("GET", "/v2/catalog/datacenters", json_reply(200, runpod_data_centers(disk))),
        ]

    def quote(self, *gpus, disk=0.1):
        adapter = self._open(ScriptedVendorTransport(self.pricing(*gpus, disk=disk)))
        return adapter.quote(self.spec, self.binding)

    def pod(self, **changes):
        values = {"name": self.binding.workload_name, "stopAt": self.binding.deadline_at}
        return runpod_pod(**(values | changes))

    def launch(self):
        quote = self.quote()
        decision = enforce_caps(quote, AMPLE, self.limits, self.spec, self.clock.now())
        return self.adapter.launch(self.spec, self.binding, quote, decision)

    def fails(self, call=None):
        with pytest.raises(ComputeVendorError) as caught:
            (call or self.launch)()
        self.transport.assert_done()
        error = caught.value
        assert LEAK_TOKEN not in str(error) + json.dumps(error.to_json())
        return error


def test_the_create_request_is_exact_and_repeatable():
    rig = Rig(settings={"data_center_ids": ["US-TX-3", "EU-RO-1"]})
    quote = rig.quote()
    request = rig.adapter.build_launch_request(rig.spec, rig.binding, quote)
    assert (request.method, request.path) == ("POST", "/v2/pods")
    assert request.headers == (("Idempotency-Key", f"tessera-{rig.binding.token}"),)
    assert request.mutating
    assert json.loads(request.body_bytes()) == {
        "name": f"tsr-{rig.binding.token}",
        "cloud": "SECURE",
        "gpu": {"id": RUNPOD_GPU, "count": 1},
        "image": rig.spec.image,
        "cmd": ["echo", "hello"],
        "env": {"SETTING": "on"},
        "disk": 20,
        "ports": [],
        "dataCenterIds": ["EU-RO-1", "US-TX-3"],
        "stopAt": rig.binding.deadline_at,
        "restarts": {"policy": "NEVER", "terminateOnExit": False},
    }
    later = replace(quote, observed_at="2026-01-01T00:01:00Z")
    again = rig.adapter.build_launch_request(rig.spec, rig.binding, later)
    assert again.body_bytes() == request.body_bytes()


def test_empty_optional_fields_are_omitted_and_entrypoint_is_sent():
    rig = Rig(one=spec(command=(), entrypoint=("/run",)))
    body = rig.adapter.build_launch_request(rig.spec, rig.binding, rig.quote()).json_body
    assert body["entrypoint"] == ["/run"]
    assert not {"cmd", "dataCenterIds", "queue", "mounts", "templateId"} & set(body)


# -- catalog and quote -------------------------------------------------------------------------


def _catalog(*rows, query=None, **settings):
    rig = Rig(("GET", "/v2/catalog/gpus", json_reply(200, {"gpus": list(rows)})), settings=settings)
    offers = rig.adapter.catalog(query or CatalogQuery())
    return offers, rig.transport.requests[0]


def test_catalog_rows():
    offers, request = _catalog(runpod_gpu(), query=CatalogQuery(gpu_count=2))
    assert dict(request.query) == {
        "include": "AVAILABILITY",
        "product": "POD",
        "count": "2",
        "cloud": "SECURE",
    }
    assert [(o.region, o.availability) for o in offers] == [
        (None, "available"),
        ("US-TX-3", "available"),
        ("EU-RO-1", "limited"),
    ]
    first = offers[0]
    assert (first.hourly_rate_usd, first.gpu_count, first.tier) == ("1.38", 2, "vram_24")
    assert (first.vcpus, first.memory_gb, first.host_trust) == (6, 41, "vendor_datacenter")


def test_the_community_cloud_has_its_own_price_ceiling_and_trust():
    offers, request = _catalog(runpod_gpu(), cloud="COMMUNITY")
    assert dict(request.query)["cloud"] == "COMMUNITY"
    assert offers[0].hourly_rate_usd == "0.34" and offers[0].host_trust == "community"
    assert _catalog(runpod_gpu(), query=CatalogQuery(gpu_count=3), cloud="COMMUNITY")[0] == ()


@pytest.mark.parametrize(
    "change", [{"secure": False}, {"memory": 6}, {"id": 5}, {"maxCount": None}, {"memory": "24"}]
)
def test_catalog_drops(change):
    assert _catalog(runpod_gpu(**change))[0] == ()


@pytest.mark.parametrize(
    ("level", "expected"),
    [
        ("HIGH", "available"),
        ("MEDIUM", "available"),
        ("LOW", "limited"),
        ("NONE", "unavailable"),
        ("PLENTY", "unknown"),
        (None, "unknown"),
    ],
)
def test_availability(level, expected):
    offers, _ = _catalog(runpod_gpu(availability=level, dataCenters=None))
    assert [offer.availability for offer in offers] == [expected]


def test_catalog_filters():
    other = runpod_gpu(id="NVIDIA H100", memory=80)
    both = (runpod_gpu(), other)
    assert {o.vendor_gpu_id for o in _catalog(*both, allowed_gpu_ids=["NVIDIA H100"])[0]} == {
        "NVIDIA H100"
    }
    assert {o.tier for o in _catalog(*both, query=CatalogQuery(tier="vram_80"))[0]} == {"vram_80"}
    regional = _catalog(runpod_gpu(), query=CatalogQuery(regions=("EU-RO-1",)))[0]
    assert [offer.region for offer in regional] == ["EU-RO-1"]
    assert Rig().adapter.catalog(CatalogQuery(pricing="spot")) == ()


def test_a_quote_prices_the_gpu_and_the_container_disk():
    quote = Rig().quote()
    # 900 s to provision + 3600 s to run + 300 s to stop.
    assert quote.billed_seconds_bound == 4800
    assert (quote.hourly_rate_usd, quote.compute_cents) == ("0.69", 92)
    assert (quote.storage_cents, quote.max_exposure_cents) == (1, 1 + 92)
    assert quote.deadline_enforcement == "vendor_native"


@pytest.mark.parametrize("disk", [None, "free", -1])
def test_an_unreadable_disk_price_leaves_the_exposure_unknown(disk):
    quote = Rig().quote(disk=disk)
    assert quote.hourly_rate_usd == "0.69" and quote.max_exposure_cents is None


def test_a_missing_gpu_type_has_no_rate():
    rig = Rig(("GET", "/v2/catalog/gpus", json_reply(200, {"gpus": []})))
    quote = rig.adapter.quote(rig.spec, rig.binding)
    assert quote.hourly_rate_usd is None and quote.vendor_gpu_id == RUNPOD_GPU


@pytest.mark.parametrize(
    ("gpu", "settings", "profile", "kind", "code"),
    [
        (
            {"availability": "NONE", "dataCenters": None},
            {},
            {},
            "quota_capacity",
            "no_capacity",
        ),
        ({}, {"data_center_ids": ["CA-MTL-1"]}, {}, "quota_capacity", "no_capacity"),
        ({}, {}, {"gpu_count": 5}, "invalid_request", "gpu_count_unsupported"),
        (None, {"allowed_gpu_ids": ["other"]}, {}, "invalid_request", "gpu_not_allowed"),
        (None, {}, {"min_vcpus": 8}, "invalid_request", "resource_floor_unsupported"),
        (None, {}, {"regions": ("US",)}, "invalid_request", "region_unsupported"),
        (
            None,
            {"data_center_ids": ["US-TX-3"]},
            {"regions": ("EU-RO-1",)},
            "invalid_request",
            "region_not_allowed",
        ),
    ],
)
def test_quote_refusals(gpu, settings, profile, kind, code):
    script = []
    if gpu is not None:
        script = [("GET", "/v2/catalog/gpus", json_reply(200, {"gpus": [runpod_gpu(**gpu)]}))]
    one = spec(profile=ResourceProfile(vendor_gpu_id=RUNPOD_GPU, **profile))
    rig = Rig(*script, settings=settings, one=one)
    error = rig.fails(lambda: rig.adapter.quote(rig.spec, rig.binding))
    assert (error.kind, error.code) == (kind, code)


def test_a_tier_takes_the_cheapest_type_in_stock():
    rows = (
        runpod_gpu(id="dear"),
        runpod_gpu(id="cheap", price={"secure": 0.5}),
        runpod_gpu(id="sold out", price={"secure": 0.1}, availability="NONE", dataCenters=None),
        runpod_gpu(id="unpriced", price={}),
        runpod_gpu(id="bigger", memory=80, price={"secure": 0.2}),
    )
    rig = Rig(one=spec(profile=ResourceProfile(tier="vram_24")))
    quote = rig.quote(*rows)
    assert (quote.vendor_gpu_id, quote.hourly_rate_usd) == ("cheap", "0.5")
    empty = Rig(("GET", "/v2/catalog/gpus", json_reply(200, {"gpus": [rows[-1]]})), one=rig.spec)
    error = empty.fails(lambda: empty.adapter.quote(empty.spec, empty.binding))
    assert error.code == "no_capacity"


@pytest.mark.parametrize(
    "settings",
    [
        {"data_center_ids": ["us-tx-3"]},
        {"data_center_ids": ["US"]},
        {"data_center_ids": ["US-TX-3"] * 17},
        {"allowed_gpu_ids": [""]},
        {"cloud": "ANY"},
        {"billing_settle_seconds": 0},
        {"extra": 1},
    ],
)
def test_settings_are_strict(settings):
    with pytest.raises(ValidationError):
        RunPodSettings(**settings)


# -- create ------------------------------------------------------------------------------------


def test_create():
    rig = Rig()
    rig.transport._script.append(("POST", "/v2/pods", json_reply(201, rig.pod())))
    result = rig.launch()
    assert result.created and result.external_id == "pod1abc"
    assert result.observation.deadline_at == rig.binding.deadline_at
    rig.transport.assert_done()


@pytest.mark.parametrize(
    ("status", "kind", "code", "retryable", "unknown"),
    [
        (400, "quota_capacity", "capacity_or_rule_rejected", False, False),
        (401, "auth", "credential_rejected", False, False),
        (402, "quota_capacity", "insufficient_balance", False, False),
        (403, "auth", "pool_forbidden", False, False),
        (413, "invalid_request", "request_rejected", False, False),
        (422, "invalid_request", "request_rejected", False, False),
        (500, "vendor_internal", "server_error", True, True),
        (202, "vendor_internal", "unexpected_queued", False, True),
        (200, "vendor_internal", "unexpected_status", False, True),
    ],
)
def test_create_refusals(status, kind, code, retryable, unknown):
    error = Rig(("POST", "/v2/pods", problem(status))).fails()
    assert (error.kind, error.code) == (kind, code)
    assert (error.retryable, error.effect_unknown) == (retryable, unknown)
    assert error.http_status == status


def test_create_rate_limited():
    reply = json_reply(429, {"title": "x"}, {"Retry-After": "12"})
    error = Rig(("POST", "/v2/pods", reply)).fails()
    assert error.kind == "rate_limit" and error.retry_after_seconds == 12
    assert not error.effect_unknown


def test_create_conflict_looks_for_the_pod_first():
    refused = ("POST", "/v2/pods", problem(409, "GPU_CONCURRENCY_EXCEEDED"))
    error = Rig(refused, ("GET", "/v2/pods", json_reply(200, runpod_list()))).fails()
    assert (error.kind, error.code) == ("quota_capacity", "account_limit_or_key_conflict")
    assert not error.effect_unknown and error.external_id is None

    rig = Rig(refused)
    rig.transport._script.append(("GET", "/v2/pods", json_reply(200, runpod_list(rig.pod()))))
    error = rig.fails()
    assert error.effect_unknown and error.external_id == "pod1abc"

    error = Rig(refused, ("GET", "/v2/pods", ScriptedFailure(500))).fails()
    assert error.code == "account_limit_or_key_conflict" and error.effect_unknown


@pytest.mark.parametrize("body", [{}, {"id": 5}, {"id": "../x"}])
def test_a_created_pod_without_a_usable_id_is_an_unknown_effect(body):
    error = Rig(("POST", "/v2/pods", json_reply(201, body))).fails()
    assert error.code == "malformed_response" and error.effect_unknown


MISMATCHES = [
    {"stopAt": None},
    {"stopAt": "2026-01-02T00:00:00Z"},
    {"name": "other"},
    {"restarts": {"policy": "ALWAYS"}},
    {"restarts": None},
    {"dataCenterId": "CA-MTL-1"},
    {"cost": 0.7},
    {"cost": None},
]


@pytest.mark.parametrize("change", MISMATCHES)
def test_a_pod_that_differs_from_the_request_is_removed(change):
    rig = Rig(settings={"data_center_ids": ["US-TX-3"]})
    rig.transport._script += [
        ("POST", "/v2/pods", json_reply(201, rig.pod(**change))),
        ("POST", f"{POD}/action", json_reply(200, rig.pod(status="EXITED"))),
        ("DELETE", POD, GONE),
    ]
    error = rig.fails()
    code = "launched_rate_above_quote" if "cost" in change else "launch_echo_mismatch"
    assert error.code == code and isinstance(error, CapExceeded) == ("cost" in change)
    assert error.external_id == "pod1abc" and not error.effect_unknown


def test_a_pod_that_could_not_be_removed_is_reported_as_such():
    rig = Rig()
    rig.transport._script += [
        ("POST", "/v2/pods", json_reply(201, rig.pod(cost=9))),
        ("POST", f"{POD}/action", ScriptedFailure(500)),
        ("DELETE", POD, ScriptedFailure(500)),
    ]
    error = rig.fails()
    assert error.effect_unknown and error.external_id == "pod1abc"


def test_the_stop_time_is_compared_as_an_instant():
    rig = Rig()
    same = rig.binding.deadline_at.replace("Z", ".000+00:00")
    rig.transport._script.append(
        ("POST", "/v2/pods", json_reply(201, rig.pod(stopAt=same, dataCenterId=None)))
    )
    assert rig.launch().created


# -- observe -----------------------------------------------------------------------------------


def _observe(pod, advance=0):
    rig = Rig(("GET", POD, json_reply(200, pod)))
    rig.clock.advance(advance)
    return rig.adapter.observe("pod1abc")


def _exited(code, **changes):
    restarts = {"policy": "NEVER", "count": 0, "lastExitCode": code}
    return runpod_pod(status="EXITED", restarts=restarts, **changes)


@pytest.mark.parametrize(
    ("pod", "state", "termination", "billing"),
    [
        (runpod_pod(status="PROVISIONING"), "provisioning", None, True),
        (runpod_pod(status="STARTING"), "provisioning", None, True),
        (runpod_pod(status="RUNNING"), "running", None, True),
        (_exited(0), "exited", Termination("completed", 0), False),
        (_exited(137), "exited", Termination("nonzero_exit", 137), False),
        (_exited(None), "exited", Termination("stopped"), False),
        (
            _exited(None, stopAt="2026-01-01T00:00:00Z"),
            "exited",
            Termination("deadline"),
            False,
        ),
        (
            _exited(None, stopAt="2026-01-02T00:00:00Z"),
            "exited",
            Termination("stopped"),
            False,
        ),
        (runpod_pod(status="ERROR"), "failed", Termination("vendor_failure"), None),
        (runpod_pod(status="TERMINATED"), "terminated", Termination("unknown"), False),
        (runpod_pod(status="Odd state!"), "unknown", None, None),
        (runpod_pod(status=None), "unknown", None, None),
    ],
)
def test_observe(pod, state, termination, billing):
    found = _observe(pod)
    assert (found.state, found.termination) == (state, termination)
    assert found.cost.billing_active is billing


def test_observe_keeps_no_environment_or_connection_detail():
    found = _observe(runpod_pod())
    text = repr(found) + json.dumps(found.to_json())
    for hidden in (LEAK_ENV, LEAK_TOKEN, "JUPYTER_PASSWORD", "ssh"):
        assert hidden not in text
    assert found.raw_status["gpu.count"] == 1
    assert found.raw_status["restarts.policy"] == "NEVER"


def test_cost_prefers_the_reported_uptime():
    running = _observe(runpod_pod(runtime={"uptime": 1800}), advance=3600).cost
    assert (running.runtime_seconds, running.estimated_cents) == (1800, 35)
    assert _observe(runpod_pod(), advance=3600).cost.runtime_seconds == 3600
    unknown = _observe(runpod_pod(startedAt=None)).cost
    assert unknown.basis == "unknown" and unknown.estimated_cents is None


def test_observe_absent_and_refusals():
    rig = Rig(("GET", POD, problem(404)))
    assert rig.adapter.observe("pod1abc").state == "terminated"
    for bad in ("", "a/b", "../pods", "x" * 65, None):
        error = Rig().fails(lambda bad=bad: Rig().adapter.observe(bad))
        assert error.code == "external_id_invalid"
    rig = Rig(("GET", POD, json_reply(200, runpod_pod(id="another"))))
    assert rig.fails(lambda: rig.adapter.observe("pod1abc")).code == "malformed_response"


# -- stop, delete, find ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("replies", "basis"),
    [
        ([json_reply(200, runpod_pod(status="EXITED"))], "stopped"),
        ([problem(409), json_reply(200, runpod_pod(status="EXITED"))], "already_stopped"),
        ([problem(409), json_reply(200, runpod_pod(status="ERROR"))], "already_stopped"),
        ([problem(409), problem(404)], "absent"),
        ([problem(404)], "absent"),
    ],
)
def test_stop(replies, basis):
    script = [("POST", f"{POD}/action", replies[0])] + [("GET", POD, r) for r in replies[1:]]
    rig = Rig(*script)
    assert rig.adapter.stop("pod1abc").basis == basis
    rig.transport.assert_done()


def test_stop_of_a_locked_pod_is_a_conflict():
    locked = json_reply(200, runpod_pod(locked=True))
    rig = Rig(("POST", f"{POD}/action", problem(409)), ("GET", POD, locked))
    error = rig.fails(lambda: rig.adapter.stop("pod1abc"))
    assert (error.kind, error.code) == ("invalid_request", "action_conflict")


def test_delete():
    assert Rig(("DELETE", POD, GONE)).adapter.cleanup("pod1abc").basis == "deleted"
    assert Rig(("DELETE", POD, problem(404))).adapter.cleanup("pod1abc").basis == "already_absent"
    rig = Rig(("DELETE", POD, problem(409)))
    assert rig.fails(lambda: rig.adapter.cleanup("pod1abc")).code == "cluster_member"


def _page(*pods, cursor=None):
    return ("GET", "/v2/pods", json_reply(200, runpod_list(*pods, cursor=cursor)))


def test_find_follows_pages_and_matches_the_exact_name():
    name = "tsr-" + "1" * 32
    rig = Rig(
        _page(runpod_pod(id="a", name=name + "0"), runpod_pod(id="b", name=name), cursor="next"),
        _page(runpod_pod(id="c", name=name.upper()), runpod_pod(id="d", name=name)),
    )
    assert [pod.external_id for pod in rig.adapter.find(name)] == ["b", "d"]
    assert [dict(r.query).get("cursor") for r in rig.transport.requests] == [None, "next"]


def test_find_does_not_claim_absence_past_the_page_bound():
    rig = Rig(*[_page(cursor=f"c{page}") for page in range(5)])
    assert rig.fails(lambda: rig.adapter.find("tsr-x")).code == "list_truncated"


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"pods": None, "pagination": {}},
        {"pods": []},
        {"pods": [], "pagination": {"nextCursor": None, "hasNextPage": True}},
        {"pods": [1], "pagination": {"nextCursor": None}},
    ],
)
def test_a_malformed_list_is_not_an_empty_one(body):
    rig = Rig(("GET", "/v2/pods", json_reply(200, body)))
    assert rig.fails(lambda: rig.adapter.find("tsr-x")).code == "malformed_response"


# -- billing -----------------------------------------------------------------------------------


ABSENT = problem(404)


def _billing(*amounts, hours=10, after=ABSENT, pod="pod1abc"):
    records = [{"podId": pod, "totalAmount": amount} for amount in amounts]
    script = [("GET", "/v2/billing/pods", json_reply(200, {"records": records, "metadata": {}}))]
    if amounts and after is not None:
        script.append(("GET", POD, after))
    rig = Rig(*script)
    rig.clock.advance(hours * 3600)
    call = lambda: rig.adapter.billed_cost(  # noqa: E731
        "pod1abc", "2026-01-01T00:20:00Z", "2026-01-01T02:00:01Z"
    )
    return rig, call


def test_billed_cost_sums_whole_hour_buckets():
    rig, call = _billing(0.46, 0.691, 0.0001)
    cost = call()
    assert (cost.billed_cents, cost.basis, cost.final) == (116, "vendor_billed", True)
    assert dict(rig.transport.requests[0].query) == {
        "podId": "pod1abc",
        "bucketSize": "hour",
        "startTime": "2026-01-01T00:00:00Z",
        "endTime": "2026-01-01T03:00:00Z",
    }


@pytest.mark.parametrize(
    ("hours", "after", "final"),
    [
        (5, problem(404), False),  # exactly the settle age is not past it
        (5.01, problem(404), True),
        (10, json_reply(200, runpod_pod(status="EXITED")), False),
    ],
)
def test_billed_cost_is_final_only_when_settled_and_old(hours, after, final):
    assert _billing(0.5, hours=hours, after=after)[1]().final is final


def test_missing_billing_records_are_unknown_not_zero():
    cost = _billing()[1]()
    assert cost.basis == "unknown" and cost.billed_cents is None and not cost.final


@pytest.mark.parametrize(("amount", "pod"), [(None, "pod1abc"), (-1, "pod1abc"), (1, "other")])
def test_an_unreadable_billing_record_is_refused(amount, pod):
    rig, call = _billing(amount, pod=pod, after=None)
    assert rig.fails(call).code == "malformed_response"


def test_the_billing_window_must_be_ordered():
    rig = Rig()
    start = rig.clock.now()
    later = (start + timedelta(hours=1)).isoformat()
    error = rig.fails(lambda: rig.adapter.billed_cost("pod1abc", later, start.isoformat()))
    assert error.code == "billing_window_invalid"
