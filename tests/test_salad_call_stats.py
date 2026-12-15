# ruff: noqa: F811
"""The guardian's Salad call counter (v0.150.0, lane 1).

Fake connections and transports only: no network, credentials or provider calls.
"""

import json
from uuid import UUID

import pytest
from test_salad_http import ID, MARKER, Factory, Response, group, run, selection
from test_salad_safety_service import GROUP as SERVICE_GROUP
from test_salad_safety_service import (
    service_case,  # noqa: F401  (fixture)
)

from tessera_control import salad_safety_service as guardian
from tessera_control.salad_call_stats import SCHEMA, SaladCallStats
from tessera_control.salad_http import SaladHTTPTransport
from tessera_control.salad_safety_service import GuardianHealth, ProviderUnknown
from tessera_control.salad_secrets import SecretBuffer

T0 = 6_000_000.0  # a whole wall minute


def flags(**extra):
    return {"html": False, "reused": False, "stale_retry": False, "retry_after": None, **extra}


def observed(factory, operation="read_group", provider_id=ID):
    """Run one transport operation with an attached observer; return the observer's calls."""
    seen = []
    s = selection()
    secret = SecretBuffer(bytearray(MARKER))
    with secret:
        transport = SaladHTTPTransport(s, connection_factory=factory)
        transport.attach(observer=lambda *a: seen.append(a))
        result = transport.send(operation, s, provider_id, secret)
    return result, seen


def test_counts_by_kind_outcome_and_purpose_per_minute():
    stats = SaladCallStats(T0)
    stats.note("read_group", "poll", "2xx", 0.1, flags(), T0 + 1)
    stats.note("read_group", "poll", "5xx", 0.2, flags(), T0 + 2)
    stats.note("read_instance", "custody_fresh", "2xx", 0.3, flags(), T0 + 3)
    stats.note("not-a-kind", "not-a-purpose", "not-an-outcome", 0.1, flags(), T0 + 4)
    current = stats.snapshot(T0 + 5)["minutes"][-1]
    assert current["start"] == T0 and current["complete"] is False and current["total"] == 4
    assert current["by_kind"]["read_group"]["n"] == 2
    assert current["by_kind"]["read_group"]["outcomes"] == {"2xx": 1, "5xx": 1}
    assert current["by_kind"]["other"]["outcomes"] == {"local": 1}
    assert current["by_purpose"] == {"custody_fresh": 1, "other": 1, "poll": 2}


def test_a_stale_resend_counts_both_wire_requests():
    """Review S5: one report with ``stale_retry`` was two requests on the wire; the stale first
    attempt is counted as a ``reset`` of the same kind and purpose. A resend whose reconnect
    failed (``connect``) sent nothing more."""
    stats = SaladCallStats(T0)
    stats.note("read_group", "poll", "2xx", 0.1, flags(reused=True, stale_retry=True), T0 + 1)
    stats.note("read_group", "poll", "connect", 0.1, flags(reused=True, stale_retry=True), T0 + 2)
    snapshot = stats.snapshot(T0 + 3)
    current = snapshot["minutes"][-1]
    assert snapshot["total"] == 3 and snapshot["sliding_60s"] == 3
    assert snapshot["stale_reconnects_total"] == 2
    assert current["total"] == 3 and current["by_purpose"] == {"poll": 3}
    assert current["by_kind"]["read_group"]["n"] == 3
    assert current["by_kind"]["read_group"]["outcomes"] == {"2xx": 1, "reset": 1, "connect": 1}


def test_minute_rollover_keeps_five_complete_minutes_and_the_current_one():
    stats = SaladCallStats(T0)
    for minute in range(8):
        for _ in range(minute + 1):
            stats.note("read_group", "poll", "2xx", 0.1, flags(), T0 + 60 * minute + 1)
    snapshot = stats.snapshot(T0 + 60 * 7 + 30)
    minutes = snapshot["minutes"]
    assert [m["start"] for m in minutes] == [T0 + 60 * m for m in range(2, 8)]
    assert [m["complete"] for m in minutes] == [True] * 5 + [False]
    assert [m["total"] for m in minutes] == [3, 4, 5, 6, 7, 8]
    assert snapshot["last_5m"]["total"] == 3 + 4 + 5 + 6 + 7
    assert snapshot["last_5m"]["by_purpose"] == {"poll": 25}
    assert snapshot["peak_minute_total"] == 8 and snapshot["total"] == 36
    summary = stats.summary(T0 + 60 * 7 + 30)
    assert summary["last_minute_total"] == 7 and summary["last_5m_total"] == 25
    # A quiet stretch: empty minutes are reported as zero, never dropped.
    later = stats.snapshot(T0 + 60 * 30)["minutes"]
    assert len(later) == 6 and all(m["total"] == 0 for m in later)


def test_percentiles_are_nearest_rank_and_capped_samples_are_flagged():
    stats = SaladCallStats(T0)
    for ms in range(1, 101):
        stats.note("read_group", "poll", "2xx", ms / 1000, flags(), T0 + 1)
    block = stats.snapshot(T0 + 2)["minutes"][-1]["by_kind"]["read_group"]
    assert (block["p50_ms"], block["p95_ms"], block["max_ms"]) == (50, 95, 100)
    assert block["samples_capped"] is False
    for _ in range(600):
        stats.note("read_instance", "poll", "2xx", 0.005, flags(), T0 + 3)
    block = stats.snapshot(T0 + 4)["minutes"][-1]["by_kind"]["read_instance"]
    assert block["n"] == 600 and block["samples_capped"] is True
    assert block["p50_ms"] == 5
    empty = SaladCallStats(T0).snapshot(T0)["last_5m"]["by_kind"]
    assert empty == {}


def test_sliding_sixty_seconds_and_peaks():
    stats = SaladCallStats(T0)
    for i in range(10):
        stats.note("read_group", "poll", "2xx", 0.1, flags(), T0 + 50 + i)  # 50..59
    for i in range(5):
        stats.note("read_group", "poll", "2xx", 0.1, flags(), T0 + 60 + i)  # 60..64
    snapshot = stats.snapshot(T0 + 65)
    assert snapshot["sliding_60s"] == 15 and snapshot["peak_sliding_60s"] == 15
    assert snapshot["peak_minute_total"] == 10
    later = stats.snapshot(T0 + 125)
    assert later["sliding_60s"] == 0 and later["peak_sliding_60s"] == 15
    assert stats.summary(T0 + 125)["sliding_60s"] == 0


def test_a_429_counts_and_keeps_retry_after_seconds_only():
    result, seen = observed(
        FactoryWith(Response(429, {"detail": "slow down"}, {"Retry-After": "7"}))
    )
    assert result.reason == "provider_unavailable" and result.http_status == 429
    [(kind, outcome, seconds, seen_flags)] = seen
    assert (kind, outcome) == ("read_group", "429")
    assert seen_flags["retry_after"] == 7 and seconds >= 0
    stats = SaladCallStats(T0)
    stats.note(kind, "poll", outcome, seconds, seen_flags, T0 + 3)
    snapshot = stats.snapshot(T0 + 4)
    assert snapshot["rate_limited_total"] == 1 and snapshot["last_429_at"] == T0 + 3
    assert snapshot["retry_after"] == {"seen": 1, "last_seconds": 7}
    assert stats.summary(T0 + 64)["rate_limited_5m"] == 1
    assert "slow down" not in json.dumps(snapshot)


class FactoryWith(Factory):
    """A Factory whose responses are prepared ``Response`` objects (headers included)."""

    def __init__(self, *responses):
        super().__init__()
        self.prepared = list(responses)

    def __call__(self, host, *, port, timeout):
        connection = super().__call__(host, port=port, timeout=timeout)
        prepared = self.prepared
        connection.getresponse = lambda: prepared.pop(0)
        return connection


def test_an_html_error_body_is_flagged_without_keeping_any_text():
    page = b"  <html><body>gateway secret-page-text</body></html>"
    _, seen = observed(FactoryWith(Response(502, page, {"Content-Type": "text/plain"})))
    [(kind, outcome, _, seen_flags)] = seen
    assert (kind, outcome, seen_flags["html"]) == ("read_group", "5xx", True)
    _, seen = observed(FactoryWith(Response(503, b"{}", {"Content-Type": "text/html; x=1"})))
    assert seen[0][3]["html"] is True
    _, seen = observed(Factory((200, group())))
    assert seen[0][1:2] == ("2xx",) and seen[0][3]["html"] is False
    stats = SaladCallStats(T0)
    stats.note("read_group", "poll", "5xx", 0.1, flags(html=True), T0 + 1)
    snapshot = stats.snapshot(T0 + 2)
    assert snapshot["html_bodies_total"] == 1
    assert "secret-page-text" not in json.dumps(snapshot)


def test_stop_start_and_delete_requests_are_named_kinds():
    _, seen = observed(Factory((200, group()), (202, b"")), "stop")
    assert [(k, o) for k, o, _, _ in seen] == [("read_group", "2xx"), ("stop", "2xx")]
    transport = SaladHTTPTransport(selection(), connection_factory=Factory())
    group_path = transport._group
    assert transport._classify_request("POST", group_path + "/start") == "start"
    assert transport._classify_request("POST", group_path + "/stop") == "stop"
    assert transport._classify_request("DELETE", group_path) == "delete"
    assert transport._classify_request("DELETE", group_path + "/other") == "other"
    # A failure record keeps its closed vocabulary (the executor validates it): ``other``.
    failed = run(Factory((200, group()), (503, {})), "stop")
    assert failed.request_kind == "other"


def test_an_observer_that_raises_never_changes_the_request_result():
    def broken(*_):
        raise RuntimeError("observer failed")

    def send(factory, operation="read_group", observer=None):
        s = selection()
        secret = SecretBuffer(bytearray(MARKER))
        with secret:
            transport = SaladHTTPTransport(s, connection_factory=factory)
            if observer is not None:
                transport.attach(observer=observer)
            result = transport.send(operation, s, ID, secret).model_dump()
        if result["observation"]:
            result["observation"].pop("observed_at", None)
        return result

    for responses in ([(200, group())], [(503, {})], [TimeoutError("slow")]):
        plain = send(Factory(*responses))
        assert send(Factory(*responses), observer=broken) == plain
    # Connect failure and timeout outcomes are named without changing the result either.
    _, seen = observed(Factory((200, group()), connect_error=OSError("refused")))
    assert seen[0][1] == "connect"
    _, seen = observed(Factory(TimeoutError("slow")))
    assert seen[0][1] == "timeout"
    _, seen = observed(Factory(ConnectionResetError("reset")))
    assert seen[0][1] == "reset"
    _, seen = observed(Factory((200, b"not json")))
    assert seen[0][1] == "malformed"


def test_health_file_carries_salad_calls_beside_guardian_passes(tmp_path):
    stats = SaladCallStats(T0)
    stats.note("read_group", "poll", "2xx", 0.1, flags(), T0 + 1)
    health = GuardianHealth(tmp_path / "health.json", interval=0)
    health.tick({"passes_over_gap": 0}, stats.snapshot(T0 + 2))
    document = json.loads((tmp_path / "health.json").read_text())
    assert document["guardian_passes"] == {"passes_over_gap": 0}
    assert document["salad_calls"]["schema"] == SCHEMA
    assert document["salad_calls"]["minutes"][-1]["total"] == 1
    # Without a counter the document keeps its old shape.
    old = GuardianHealth(tmp_path / "old.json", interval=0)
    old.tick({"passes_over_gap": 0})
    assert "salad_calls" not in json.loads((tmp_path / "old.json").read_text())


def test_the_health_block_is_built_only_when_the_file_is_written(tmp_path):
    """Review N1: ``serve`` hands the health tick a builder; a pass that does not write the
    file (the 5 s interval) does not build the snapshot."""
    stats = SaladCallStats(T0)
    stats.note("read_group", "poll", "2xx", 0.1, flags(), T0 + 1)
    built = []

    def build():
        built.append(1)
        return stats.snapshot(T0 + 2)

    health = GuardianHealth(tmp_path / "health.json", interval=3600)
    for _ in range(5):
        health.tick({"passes_over_gap": 0}, build)
    assert len(built) == 1  # the first tick wrote; four more passes built nothing
    assert json.loads((tmp_path / "health.json").read_text())["salad_calls"]["total"] == 1
    health.stop()
    assert len(built) == 2  # the final document is current


def test_capacity_answer_carries_the_compact_block_and_old_readers_still_parse_it(
    service_case,
):
    service, body, *_ = service_case
    answer = service.admin(dict(operation="open_frames", reservation=body["reservation"]))
    compact = answer["salad_calls"]
    assert set(compact) == {
        "sliding_60s",
        "last_minute_total",
        "last_5m_total",
        "rate_limited_5m",
        "timeouts_5m",
    }
    assert all(type(v) is int for v in compact.values())
    assert len(json.dumps(compact)) < 300
    # The required fields an older reader uses are unchanged.
    for key in ("reservation", "open_billable_frames", "max_open_billable_frames"):
        assert key in answer
    assert "provider_reads" in answer


def test_the_block_holds_no_names_ids_paths_or_secret(service_case):
    service, body, *_ = service_case
    data = group()
    data.update(id=str(UUID(SERVICE_GROUP)), replicas=2, restart_policy="always", priority="low")
    factory = Factory((200, data), (202, b""))
    service.transport_factory = lambda selection: SaladHTTPTransport(
        selection, connection_factory=factory
    )
    assignment = service._assignment(service._row(body["reservation"]))
    assert service._stop(assignment) == "pending"
    snapshot = service.salad_calls()
    current = snapshot["minutes"][-1]
    assert current["by_kind"]["stop"]["outcomes"] == {"2xx": 1}
    assert current["by_purpose"]["stop"] == 2  # the identity read and the POST
    dumped = json.dumps(snapshot) + json.dumps(
        service.admin(dict(operation="open_frames", reservation=body["reservation"]))["salad_calls"]
    )
    salad = body["proposal"]["selection"]["salad"]
    for private in (
        salad["organization"],
        salad["project"],
        salad["group"],
        SERVICE_GROUP,
        SERVICE_GROUP.replace("-", ""),
        body["reservation"],
        MARKER.decode(),
        "/api/",
    ):
        assert private not in dumped


def test_a_transport_without_attach_still_works(service_case):
    service, body, _, _, clock, provider, _, _ = service_case
    assert not hasattr(provider.factory(None), "attach")
    before = len(provider.calls)
    clock[0] += 30
    service.loop()
    assert len(provider.calls) > before
    assert service.salad_calls()["total"] == 0  # nothing observed, nothing invented


def test_provider_unknown_carries_the_http_status_and_text_is_unchanged(service_case):
    service, body, *_ = service_case
    factory = FactoryWith(Response(429, {"detail": "busy"}, {"Retry-After": "12"}))
    service.transport_factory = lambda selection: SaladHTTPTransport(
        selection, connection_factory=factory
    )
    row = service._row(body["reservation"])
    with pytest.raises(ProviderUnknown) as caught:
        service._bounded_send(row, "read_group", row["provider_id"])
    error = caught.value
    assert str(error) == "provider_unknown"
    assert (error.http_status, error.retry_after_seconds) == (429, 12)
    assert error.detail == "non_2xx_4xx"
    assert ProviderUnknown("x").http_status is None
    assert guardian.ProviderUnknown("x").retry_after_seconds is None
    assert service.salad_calls()["rate_limited_total"] == 1
