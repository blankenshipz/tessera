"""The guardian stays responsive at scale (ADR 0228).

* one project group-list read per pass, shared by every watched frame; a partial list never
  counts as absence and keeps each frame's prior resolution;
* a failed or timed-out watch read keeps the resolution and retries on a bounded clock, then
  enters the named ``needs_operator`` watch state (event, counted again) until a read succeeds
  or an operator reconciles;
* absence and watch reads stop when the pass's absence budget is spent;
* ``delete_settled_group`` deletes only a bound, self-confirmed stopped frame whose fresh exact
  read shows a stopped empty group; anything uncertain is kept;
* a load case: 150 groups, 14 watched frames, slow reads: pass time bounded, creates proceed,
  and the per-run cap still stops a running frame.

Real guardian service and store on a fake provider; no network.
"""

from __future__ import annotations

import hashlib
import json

import pytest

pytest.importorskip("cryptography")
from test_salad_group_list_read import leftovers
from test_salad_http import GROUP_404, MARKER, Factory, selection
from test_salad_safety_concurrent_frames import _body, _close_absent, _service
from test_salad_safety_service import (  # noqa: F401 (service_case is a fixture)
    GROUP,
    Provider,
    _kinds,
    encoded,
    service_case,
)

from tessera_control.salad_safety_service import (
    ABSENCE_PASS_BUDGET_SECONDS,
    LOST_CREATE_READ_SECONDS,
    LOST_CREATE_WATCH_INTERVAL_SECONDS,
    SETTLED_GROUP_MIN_AGE_SECONDS,
    WATCH_READ_FAILURE_CLOCK_SECONDS,
)


def _result(status, observation=None):
    return type("Result", (), dict(status=status, observation=observation))()


class ListingProvider(Provider):
    """The shared fake plus the pass-shared list read and the exact-name read.

    ``groups`` is the project's listed names; ``list_mode`` is complete, partial, unknown or
    raise; ``name_mode`` is not_found, present, unknown or raise; ``latency`` seconds are added
    to the clock by every provider request (a slow provider)."""

    def __init__(self):
        super().__init__()
        self.groups = [f"leftover-{i}" for i in range(20)]
        self.list_mode = "complete"
        self.name_mode = "not_found"
        self.latency = 0.0
        self.delete_mode = "accepted"
        self.group_gone = False  # the exact read finds the bound group deleted (404)

    def _slow(self):
        if self.latency:
            self.now[0] += self.latency

    def factory(self, selection):
        inner = super().factory(selection)
        owner = self

        class Transport:
            def gpu_class(self, chosen, secret):
                owner._slow()
                return inner.gpu_class(chosen, secret)

            def read_absence(self, chosen, secret):  # never used once list_groups exists
                owner.calls.append("read_absence")
                raise AssertionError("per-frame read_absence with a shared list available")

            def list_groups(self, chosen, secret):
                owner.calls.append("list_groups")
                owner._slow()
                if owner.list_mode == "raise":
                    raise TimeoutError("read timed out")
                if owner.list_mode == "unknown":
                    return _result("unknown")
                return _result(
                    "observed",
                    dict(
                        list_read=owner.list_mode,
                        names=sorted(owner.groups),
                        count=len(owner.groups),
                    ),
                )

            def read_name(self, chosen, secret):
                owner.calls.append("read_name")
                owner._slow()
                if owner.name_mode == "raise":
                    raise TimeoutError("read timed out")
                if owner.name_mode == "unknown":
                    return _result("unknown")
                return _result("observed", dict(group_not_found=owner.name_mode == "not_found"))

            def send(self, action, chosen, provider_id, secret):
                owner._slow()
                if action == "delete":
                    owner.calls.append("delete")
                    if owner.delete_mode == "raise":
                        raise TimeoutError("delete timed out")
                    if owner.delete_mode == "unknown":
                        return _result("unknown")
                    if owner.delete_mode == "gone":
                        return _result(
                            "observed",
                            dict(
                                provider_id=provider_id,
                                state="deleted",
                                response_status=404,
                                already_gone=True,
                            ),
                        )
                    status = 204 if owner.delete_mode == "204" else 202
                    return _result(
                        "pending",
                        dict(provider_id=provider_id, state="unknown", response_status=status),
                    )
                if action == "read_instance" and owner.group_gone:
                    owner.calls.append(action)
                    gone = _result("unknown")
                    gone.reason = "group_gone"
                    return gone
                return inner.send(action, chosen, provider_id, secret)

        return Transport()


def _watched(tmp_path, count, **kwargs):
    """``count`` never-bound frames resolved lost-create absent (under the 24 h watch)."""
    provider = ListingProvider()
    s, clock, provider = _service(tmp_path, provider, **kwargs)
    provider.now = clock
    bodies = []
    for i in range(count):
        body = _body(f"{i:032x}", clock[0])
        s.loop()
        s.admin(body)
        _close_absent(s, body)
        bodies.append(body)
    s.loop()
    s.next_absence.clear()
    for body in bodies:  # every watch read due now
        s.next_absence[body["reservation"]] = clock[0]
    provider.calls.clear()
    return s, clock, provider, bodies


def _row(s, body):
    return s._row(body["reservation"])


def _watch(s, body):
    return s._status(_row(s, body))["lost_create_watch"]


# -- one shared list read ------------------------------------------------------------------


def test_one_list_read_per_pass_decides_every_watched_frame(tmp_path):
    s, clock, provider, bodies = _watched(tmp_path, 13)
    try:
        s.loop()
        assert provider.calls.count("list_groups") == 1
        assert provider.calls.count("read_name") == 0
        for body in bodies:
            assert _row(s, body)["lost_create_resolution"] is not None
            assert s.next_absence[body["reservation"]] >= clock[0] + 59
        # Nothing is due again until the watch interval: no list read in the next pass.
        provider.calls.clear()
        clock[0] += 5
        s.loop()
        assert "list_groups" not in provider.calls
    finally:
        s.close()


def test_a_group_listed_in_the_shared_list_voids_its_frame_only(tmp_path):
    s, clock, provider, bodies = _watched(tmp_path, 3)
    try:
        late = bodies[1]["proposal"]["selection"]["salad"]["group"]
        provider.groups.append(late)
        s.loop()
        assert _row(s, bodies[1])["lost_create_resolution"] is None
        assert "lost_create_late_group_observed" in _kinds(s)
        assert _row(s, bodies[0])["lost_create_resolution"] is not None
        assert _row(s, bodies[2])["lost_create_resolution"] is not None
        assert provider.calls.count("list_groups") == 1
    finally:
        s.close()


@pytest.mark.parametrize("list_mode", ["partial", "unknown", "raise"])
def test_a_partial_or_failed_list_is_never_absence_and_keeps_the_resolution(tmp_path, list_mode):
    s, clock, provider, bodies = _watched(tmp_path, 3)
    try:
        provider.list_mode = list_mode
        provider.name_mode = "unknown"  # and the exact read proves nothing either
        s.loop()
        assert provider.calls.count("list_groups") == 1
        assert provider.calls.count("read_name") == 1  # one exact read per pass (the slot)
        for body in bodies:
            assert _row(s, body)["lost_create_resolution"] is not None
        assert "lost_create_resolution_voided" not in _kinds(s)
        states = sorted(_watch(s, body)["state"] for body in bodies)
        assert states == ["ok", "ok", "retrying"]
    finally:
        s.close()


def test_a_partial_list_with_an_exact_404_keeps_and_counts_as_a_successful_read(tmp_path):
    s, clock, provider, bodies = _watched(tmp_path, 1)
    try:
        provider.list_mode = "partial"
        provider.groups = [f"leftover-{i}" for i in range(150)]
        s.loop()
        assert (
            provider.calls == ["list_groups", "read_name"] or provider.calls.count("read_name") == 1
        )
        assert _row(s, bodies[0])["lost_create_resolution"] is not None
        assert _watch(s, bodies[0])["state"] == "ok"
    finally:
        s.close()


def test_a_partial_list_never_resolves_a_lost_create_automatically(tmp_path):
    from tessera_control.salad_safety_service import LOST_CREATE_MARGIN_SECONDS

    provider = ListingProvider()
    s, clock, provider = _service(tmp_path, provider)
    provider.now = clock
    provider.group_missing = True
    try:
        body = _body("a" * 32, clock[0])
        s.loop()
        s.admin(body)
        s.admin(dict(operation="ready", reservation=body["reservation"]))
        s.admin(dict(operation="cancel", reservation=body["reservation"]))
        provider.list_mode = "partial"
        clock[0] = body["deadline"] + LOST_CREATE_MARGIN_SECONDS
        s.loop()
        assert _row(s, body)["lost_create_resolution"] is None
        assert "project_group_list_full" in _kinds(s)
        # The same frame with a complete shared list resolves.
        provider.list_mode = "complete"
        clock[0] += LOST_CREATE_READ_SECONDS
        s.loop()
        assert _row(s, body)["lost_create_resolution"] is not None
        assert _kinds(s)[-1] == "lost_create_absent_reconciled"
    finally:
        s.close()


# -- the bounded watch-read clock ----------------------------------------------------------


@pytest.mark.parametrize("name_mode", ["unknown", "raise"])
def test_failed_watch_reads_keep_then_need_an_operator_then_recover(tmp_path, name_mode):
    s, clock, provider, bodies = _watched(tmp_path, 1, max_open_billable_frames=1)
    body = bodies[0]
    try:
        provider.list_mode = "unknown"
        provider.name_mode = name_mode
        s.loop()
        assert _watch(s, body)["state"] == "retrying"
        assert _row(s, body)["lost_create_resolution"] is not None
        # Retried every LOST_CREATE_READ_SECONDS; still kept and not counted until the clock.
        while clock[0] - _row(s, body)["watch_failing_since"] < WATCH_READ_FAILURE_CLOCK_SECONDS:
            assert s._open_billable_frames("z" * 32, account=False) == 0
            clock[0] += LOST_CREATE_READ_SECONDS
            s.loop()
        assert _watch(s, body)["state"] == "needs_operator"
        assert _kinds(s).count("lost_create_watch_needs_operator") == 1
        # Deduplicated: far fewer failure events than reads.
        assert _kinds(s).count("lost_create_watch_read_failed") < 40
        # Counted again (fail closed): a new reserve is refused by the open-frame fence.
        assert s._open_billable_frames("z" * 32, account=False) == 1
        s.loop()
        with pytest.raises(ValueError, match="single_operation_orphan_exposure"):
            s.admin(_body("f" * 32, clock[0]))
        # A later successful read ends it without hands.
        provider.list_mode = "complete"
        clock[0] += LOST_CREATE_READ_SECONDS
        s.loop()
        assert _watch(s, body)["state"] == "ok"
        assert _kinds(s)[-1] == "lost_create_watch_recovered"
        s.loop()
        s.admin(_body("f" * 32, clock[0]))
    finally:
        s.close()


def test_a_needs_operator_watch_is_read_past_the_24_hour_window(tmp_path):
    s, clock, provider, bodies = _watched(tmp_path, 1)
    body = bodies[0]
    try:
        with s.db:
            s.db.execute(
                "UPDATE reservations SET watch_failing_since=?,watch_needs_operator=1",
                (clock[0],),
            )
        clock[0] += 2 * 86400
        s.resolver.expires_at = clock[0] + 3600  # the guardian's credential is current
        s.next_absence[body["reservation"]] = clock[0]
        s.loop()
        assert provider.calls.count("list_groups") == 1
        assert _watch(s, body)["state"] == "ok"
    finally:
        s.close()


def test_an_operator_reconcile_clears_needs_operator_only_on_fresh_absence(tmp_path):
    s, clock, provider, bodies = _watched(tmp_path, 1)
    body = bodies[0]
    reconcile = dict(operation="reconcile", reservation=body["reservation"], attestation="ops")
    try:
        with s.db:
            s.db.execute(
                "UPDATE reservations SET watch_failing_since=?,watch_needs_operator=1",
                (clock[0],),
            )
        provider.name_mode = "unknown"
        with pytest.raises(ValueError, match="lost_create_absence_unconfirmed"):
            s.admin(reconcile)
        assert _watch(s, body)["state"] == "needs_operator"
        provider.name_mode = "not_found"
        provider.list_mode = "partial"  # the operator path accepts a reached partial list
        status = s.admin(reconcile)
        assert status["lost_create_watch"]["state"] == "ok"
        detail = json.loads(
            s.db.execute(
                "SELECT detail FROM events WHERE kind='operator_lost_create_watch_cleared'"
            ).fetchone()[0]
        )
        assert detail["attestation"] == "sha256:" + hashlib.sha256(b"ops").hexdigest()
    finally:
        s.close()


# -- the pass budget and the load case ------------------------------------------------------


def test_absence_reads_stop_when_the_pass_budget_is_spent(tmp_path):
    s, clock, provider, bodies = _watched(tmp_path, 4)
    try:
        provider.list_mode = "partial"
        provider.latency = ABSENCE_PASS_BUDGET_SECONDS + 1  # the list read alone spends it
        s.loop()
        assert provider.calls.count("list_groups") == 1
        assert provider.calls.count("read_name") == 0  # deferred, not failed
        for body in bodies:
            assert _watch(s, body)["state"] == "ok"
            assert _row(s, body)["lost_create_resolution"] is not None
    finally:
        s.close()


def _running_frame(s, clock, provider, operation):
    body = _body(operation, clock[0], seconds=300, workload_seconds=60)
    s.loop()
    s.admin(body)
    s.admin(
        dict(
            operation="bind", reservation=body["reservation"], provider_id=GROUP, allocation_id=None
        )
    )
    provider.state = "running"
    s.loop()
    return body


def test_load_150_groups_14_watched_frames_slow_reads(tmp_path):
    s, clock, provider, bodies = _watched(tmp_path, 14, max_open_billable_frames=2)
    try:
        provider.groups = [f"leftover-{i}" for i in range(150)]
        provider.list_mode = "partial"  # 150 groups: the list is never complete
        provider.latency = 4.5  # every provider request takes 4.5 s
        passes = []
        for _ in range(20):
            started = clock[0]
            s.loop()
            passes.append(clock[0] - started)
            # Creates proceed between passes: the loop is fresh and the fence is not full.
            assert s._open_billable_frames("z" * 32, account=False) == 0
        # At most one list read and one exact read per pass: 2 slow requests.
        assert max(passes) <= 2 * 4.5 + 0.001
        assert provider.calls.count("list_groups") <= 20
        assert provider.calls.count("read_name") <= 20
        assert all(_row(s, b)["lost_create_resolution"] is not None for b in bodies)
        assert "lost_create_resolution_voided" not in _kinds(s)
        # A reserve answered right after a pass, as the serve loop does.
        s.loop()
        new = _body("e" * 32, clock[0])
        s.admin(new, accepted_at=clock[0])
        assert s._row(new["reservation"]) is not None
    finally:
        s.close()


def test_load_the_per_run_cap_still_stops_a_running_frame(tmp_path):
    s, clock, provider, bodies = _watched(tmp_path, 13, max_open_billable_frames=2)
    try:
        provider.groups = [f"leftover-{i}" for i in range(150)]
        provider.list_mode = "partial"
        body = _running_frame(s, clock, provider, "c" * 32)
        provider.latency = 4.5
        provider.calls.clear()
        clock[0] = body["deadline"] + 1  # past the route deadline: the guardian must stop
        s.loop()
        s.loop()
        assert "stop" in provider.calls
        assert s._row(body["reservation"])["recovery"] == 1
    finally:
        s.close()


# -- settled-group delete -------------------------------------------------------------------


def _stopped_frame(case):
    s, b, request, token, clock, provider, *_ = case
    listing = ListingProvider()
    listing.now = clock
    listing.clock = provider.clock
    listing.state = "running"
    s.transport_factory = listing.factory
    assert s.workload("/v1/workload/begin-once", dict(binding=request), token)["granted"]
    output = {"schema": "isolated-output", "result": 1}
    digest = hashlib.sha256(encoded(output)).hexdigest()
    s.workload("/v1/workload/output", dict(binding=request, output=output, sha256=digest), token)
    listing.state = "stopped"
    clock[0] += 5
    s.loop()
    assert s.admin(dict(operation="status", reservation=b["reservation"]))["status"] == "stopped"
    s.resolver.expires_at = clock[0] + 3 * SETTLED_GROUP_MIN_AGE_SECONDS
    clock[0] += SETTLED_GROUP_MIN_AGE_SECONDS  # the post-stop reads are long done
    return s, b, clock, listing


def _delete(s, b, clock):
    s.loop()
    return s.admin(
        dict(operation="delete_settled_group", reservation=b["reservation"]), accepted_at=clock[0]
    )


def test_a_settled_stopped_group_is_deleted_once_with_a_receipt(service_case):  # noqa: F811
    s, b, clock, provider = _stopped_frame(service_case)
    reply = _delete(s, b, clock)
    assert reply["deleted"] is True and reply["already_deleted"] is False
    assert reply["provider_id"] == GROUP and len(reply["event_digest"]) == 64
    event = s.db.execute(
        "SELECT sequence, detail FROM events WHERE kind='settled_group_deleted'"
    ).fetchone()
    assert event[0] == reply["event_sequence"]
    assert hashlib.sha256(event[1].encode()).hexdigest() == reply["event_digest"]
    assert provider.calls.count("delete") == 1
    again = _delete(s, b, clock)
    assert again["already_deleted"] is True and provider.calls.count("delete") == 1
    assert s.admin(dict(operation="status", reservation=b["reservation"]))["group_deleted"]


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (lambda p: setattr(p, "pending_change", True), "group_cleanup_not_stopped"),
        (lambda p: setattr(p, "counts_complete", False), "group_cleanup_uncertain"),
        (
            lambda p: setattr(
                p,
                "counts",
                dict(allocating_count=1, creating_count=0, running_count=0, stopping_count=0),
            ),
            "group_cleanup_has_instances",
        ),
        (lambda p: setattr(p, "read_failures", 5), "group_cleanup_read_failed"),
        (lambda p: setattr(p, "group_state", "running"), "group_cleanup_not_stopped"),
    ],
)
def test_an_uncertain_group_is_never_deleted(service_case, change, code):  # noqa: F811
    s, b, clock, provider = _stopped_frame(service_case)
    change(provider)
    with pytest.raises(ValueError, match=code):
        _delete(s, b, clock)
    assert "delete" not in provider.calls
    assert not s._row(b["reservation"])["group_deleted"]


@pytest.mark.parametrize("mode", ["unknown", "raise"])
def test_an_unconfirmed_delete_is_recorded_and_kept(service_case, mode):  # noqa: F811
    s, b, clock, provider = _stopped_frame(service_case)
    provider.delete_mode = mode
    with pytest.raises(ValueError, match="group_cleanup_delete_unconfirmed"):
        _delete(s, b, clock)
    assert "settled_group_delete_unconfirmed" in _kinds(s)
    assert not s._row(b["reservation"])["group_deleted"]
    provider.delete_mode = "accepted"
    assert _delete(s, b, clock)["deleted"] is True


def test_a_frame_not_self_confirmed_stopped_is_never_deleted(service_case):  # noqa: F811
    s, b, request, token, clock, provider, *_ = service_case
    listing = ListingProvider()
    listing.now = clock
    listing.clock = provider.clock
    listing.state = "running"
    s.transport_factory = listing.factory
    with pytest.raises(ValueError, match="group_cleanup_not_stopped"):
        _delete(s, b, clock)
    with s.db:
        s.db.execute("UPDATE reservations SET allocation_uncertain=1")
    listing.state = "stopped"
    clock[0] += 5
    s.loop()
    with pytest.raises(ValueError, match="group_cleanup_"):
        _delete(s, b, clock)
    assert "delete" not in listing.calls


def test_a_never_bound_frame_and_a_stale_loop_refuse(tmp_path):
    s, clock, provider, bodies = _watched(tmp_path, 1)
    try:
        with pytest.raises(ValueError, match="group_cleanup_unbound"):
            _delete(s, bodies[0], clock)
        clock[0] += 10
        with pytest.raises(ValueError, match="guardian_loop_unready"):
            s.admin(
                dict(operation="delete_settled_group", reservation=bodies[0]["reservation"]),
                accepted_at=clock[0],
            )
    finally:
        s.close()


def test_a_group_is_not_deleted_before_its_minimum_age(service_case):  # noqa: F811
    s, b, clock, provider = _stopped_frame(service_case)
    terminal = s.db.execute(
        "SELECT MIN(at) FROM frame_records WHERE kind='terminal' AND reservation=?",
        (b["reservation"],),
    ).fetchone()[0]
    clock[0] = terminal + SETTLED_GROUP_MIN_AGE_SECONDS - 1
    with pytest.raises(ValueError, match="group_cleanup_too_recent"):
        _delete(s, b, clock)
    assert "delete" not in provider.calls
    clock[0] = terminal + SETTLED_GROUP_MIN_AGE_SECONDS
    assert _delete(s, b, clock)["deleted"] is True


def test_a_204_delete_is_a_deletion(service_case):  # noqa: F811
    s, b, clock, provider = _stopped_frame(service_case)
    provider.delete_mode = "204"
    reply = _delete(s, b, clock)
    assert reply["deleted"] is True and reply["response_status"] == 204


@pytest.mark.parametrize("where", ["read", "delete"])
def test_an_already_gone_group_is_idempotent_success_recorded_once(service_case, where):  # noqa: F811
    s, b, clock, provider = _stopped_frame(service_case)
    if where == "read":
        provider.group_gone = True  # deleted by hand before control asked
    else:
        provider.delete_mode = "gone"  # gone between the read and the DELETE
    reply = _delete(s, b, clock)
    assert reply["deleted"] is True and reply["already_gone"] is True
    assert reply["response_status"] == 404
    assert provider.calls.count("delete") == (0 if where == "read" else 1)
    calls = len(provider.calls)
    again = _delete(s, b, clock)
    assert again["already_deleted"] is True
    assert len(provider.calls) == calls  # answered from the receipt: no provider read
    assert _kinds(s).count("settled_group_deleted") == 1


@pytest.mark.parametrize("mode", ["accepted", "204", "gone"])
def test_control_accepts_the_guardian_real_reply(service_case, mode):  # noqa: F811
    from tessera_control.guardian_record_reader import validate_delete_reply

    s, b, clock, provider = _stopped_frame(service_case)
    provider.delete_mode = mode
    reply = _delete(s, b, clock)
    assert validate_delete_reply(reply, b["reservation"]) == reply
    again = _delete(s, b, clock)
    assert validate_delete_reply(again, b["reservation"]) == again


def test_the_receipt_event_and_column_commit_together(service_case, monkeypatch):  # noqa: F811
    s, b, clock, provider = _stopped_frame(service_case)

    def broken(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(s, "_frame_note", broken)
    with pytest.raises(RuntimeError):
        _delete(s, b, clock)
    assert "settled_group_deleted" not in _kinds(s)
    assert not s._row(b["reservation"])["group_deleted"]


def test_a_watch_read_deferred_a_whole_interval_starts_the_clock(tmp_path):
    s, clock, provider, bodies = _watched(tmp_path, 1)
    body = bodies[0]
    try:
        provider.list_mode = "partial"
        provider.latency = ABSENCE_PASS_BUDGET_SECONDS + 1  # every pass spends its budget
        s.loop()
        assert _watch(s, body)["state"] == "ok"  # deferred once: nothing learned
        clock[0] += LOST_CREATE_WATCH_INTERVAL_SECONDS
        s.loop()
        assert _watch(s, body)["state"] == "retrying"
        assert _row(s, body)["lost_create_resolution"] is not None
    finally:
        s.close()


# -- the transport reads --------------------------------------------------------------------


def _read(method, *responses):
    from tessera_control.salad_http import SaladHTTPTransport
    from tessera_control.salad_secrets import SecretBuffer

    f = Factory(*responses)
    chosen = selection()
    with SecretBuffer(bytearray(MARKER)) as secret:
        result = getattr(SaladHTTPTransport(chosen, connection_factory=f), method)(chosen, secret)
    assert MARKER.decode() not in result.model_dump_json()
    assert all(m == "GET" and "?" not in path for m, path, _, _ in f.calls)
    return result, f


def test_transport_list_groups_is_one_read_complete_partial_or_failed():
    result, f = _read("list_groups", (200, leftovers(99)))
    assert result.observation["list_read"] == "complete" and result.observation["count"] == 99
    assert len(f.calls) == 1
    result, _ = _read("list_groups", (200, leftovers(150)))
    assert result.observation["list_read"] == "partial"
    assert len(result.observation["names"]) == 150
    result, _ = _read("list_groups", (500, {}))
    assert result.status == "unknown"


def test_transport_read_name_is_one_exact_read():
    result, f = _read("read_name", (404, GROUP_404))
    assert result.observation["group_not_found"] is True and len(f.calls) == 1
    result, _ = _read("read_name", (404, {"title": "Gone", "status": 404}))
    assert result.status == "unknown"


@pytest.mark.parametrize("status", [200, 202, 204])
def test_transport_delete_acknowledges_any_2xx_without_parsing_the_body(status):
    from test_salad_http import group, run

    f = Factory((200, group()), (status, b""))
    result = run(f, "delete")
    assert result.status == "pending" and result.observation["response_status"] == status


def test_transport_delete_404_is_already_gone():
    from test_salad_http import group, run

    f = Factory((200, group()), (404, GROUP_404))
    result = run(f, "delete")
    assert result.status == "observed"
    assert result.observation["already_gone"] is True
    assert result.observation["response_status"] == 404
