"""Configurable route and campaign concurrency limits (ADR 0254).

The literal 1..4 route-width bounds became one installation hard cap; the campaign limit may be
raised as well as lowered under the binding layer; a read-only view shows every layer. ADR 0281
narrows the authority rule: an agent only lowers a limit, a person raises it
(``agent_cap_concurrency``), whoever set the current value.
"""

from __future__ import annotations

import json
import typing

import pytest
from pydantic import ValidationError
from test_campaign_steering_controls import Steer

from tessera_control import campaign_limits, salad_safety_service
from tessera_control.campaign_provider_salad import config_sections
from tessera_control.campaign_provider_worker import ProvidersFile
from tessera_control.campaign_salad_executor import ExecutorConfig
from tessera_control.campaign_salad_slots import _Reader, executor_report
from tessera_control.concurrency_ceiling import operator_concurrency_ceiling
from tessera_control.execution import ConcurrencyAboveCeiling
from tessera_control.route_width import ROUTE_WIDTH_HARD_CAP, is_route_width
from tessera_control.startup_checks import width_finding
from tessera_control.store import Conflict, Forbidden, canonical_digest
from tessera_control.worker_models import SaladRouteCapacity

CAPACITY = {
    "max_concurrent_paid_routes": 2,
    "in_flight": 0,
    "leased_pending": 0,
    "lease_at_admission": True,
}


@pytest.fixture(autouse=True)
def _default_ceiling(monkeypatch):
    monkeypatch.delenv("TESSERA_MAX_PROJECT_CONCURRENCY", raising=False)
    operator_concurrency_ceiling.cache_clear()
    yield
    operator_concurrency_ceiling.cache_clear()


def _le(model, field):
    """The ``le`` bound pydantic enforces on ``model.field`` (through Optional/Annotated)."""
    info = model.model_fields[field]
    for item in info.metadata:
        if getattr(item, "le", None) is not None:
            return item.le
    for arg in typing.get_args(info.annotation):
        for item in getattr(arg, "__metadata__", ()):
            if getattr(item, "le", None) is not None:
                return item.le
            for inner in getattr(item, "metadata", ()):
                if getattr(inner, "le", None) is not None:
                    return inner.le
    raise AssertionError(f"no le bound on {model.__name__}.{field}")


# -- 1. the operator ceiling, not a code constant ----------------------------------------------


def test_the_hard_cap_is_above_the_old_literal_and_below_the_project_cap():
    from tessera_control.concurrency_ceiling import HARD_PROJECT_CONCURRENCY_CAP

    assert 4 < ROUTE_WIDTH_HARD_CAP <= HARD_PROJECT_CONCURRENCY_CAP
    assert [is_route_width(v) for v in (1, 5, ROUTE_WIDTH_HARD_CAP)] == [True] * 3
    assert not any(is_route_width(v) for v in (0, ROUTE_WIDTH_HARD_CAP + 1, True, 2.0, "2"))


def test_capacity_report_bound_is_never_narrower_than_the_executor_bound():
    executor = _le(ExecutorConfig, "max_concurrent_paid_routes")
    report = _le(SaladRouteCapacity, "max_concurrent_paid_routes")
    control = _le(ProvidersFile, "salad_max_concurrent_routes")
    assert report >= executor == ROUTE_WIDTH_HARD_CAP
    assert control == ROUTE_WIDTH_HARD_CAP
    # Deploy order: an older executor (width at most 4) is always accepted by this control.
    for old in (1, 2, 3, 4):
        SaladRouteCapacity.model_validate(dict(CAPACITY, max_concurrent_paid_routes=old))


@pytest.mark.parametrize("width", [5, 8, ROUTE_WIDTH_HARD_CAP])
def test_report_and_control_width_accept_values_above_four(width):
    assert (
        SaladRouteCapacity.model_validate(
            dict(CAPACITY, max_concurrent_paid_routes=width)
        ).max_concurrent_paid_routes
        == width
    )
    assert (
        ProvidersFile.model_validate(
            {"salad_max_concurrent_routes": width}
        ).salad_max_concurrent_routes
        == width
    )
    for section in config_sections():
        section.validate({"salad_max_concurrent_routes": width})


@pytest.mark.parametrize("width", [0, ROUTE_WIDTH_HARD_CAP + 1, True])
def test_report_and_control_width_refuse_outside_the_hard_cap(width):
    with pytest.raises(ValidationError):
        SaladRouteCapacity.model_validate(dict(CAPACITY, max_concurrent_paid_routes=width))
    with pytest.raises(ValidationError):
        ProvidersFile.model_validate({"salad_max_concurrent_routes": width})
    for section in config_sections():
        with pytest.raises(ValueError, match="salad_max_concurrent_routes"):
            section.validate({"salad_max_concurrent_routes": width})


class _Rows:
    def __init__(self, capacity):
        self.capacity = capacity

    def one(self, sql, params):
        payload = {"salad_route_capacity": self.capacity}
        return {"payload_json": json.dumps(payload), "created_at": "2026-12-01T00:00:00Z"}

    def rows(self, sql, params):
        return [self.one(sql, params)]


def test_the_slot_ledger_reads_a_report_above_four_and_not_above_the_cap():
    wide = executor_report(_Reader(_Rows(dict(CAPACITY, max_concurrent_paid_routes=8))), "w")
    assert wide["valid"] is True and wide["max"] == 8
    over = dict(CAPACITY, max_concurrent_paid_routes=ROUTE_WIDTH_HARD_CAP + 1)
    assert executor_report(_Reader(_Rows(over)), "w")["valid"] is False


# -- 2. guardian ---------------------------------------------------------------------------------


def test_guardian_frame_limit_and_the_timing_assertion_is_intact():
    # ADR 0275 (q-2826) raised the guardian's frame limit from 4 to 16; the original range keeps
    # its liveness maximum, and every count up to the new limit keeps the per-pass assertion.
    s = salad_safety_service
    assert s.ORIGINAL_MAX_OPEN_BILLABLE_FRAMES == 4
    assert s.MAX_OPEN_BILLABLE_FRAMES_LIMIT == 16
    for frames in range(1, s.MAX_OPEN_BILLABLE_FRAMES_LIMIT + 1):
        pass_seconds = (
            s.UNIX_ADMIN_FRAME_SECONDS
            + s.UNIX_ADMIN_BUDGET_SECONDS
            + s.CHUNK_REQUEST_SECONDS
            + s.LOOP_PASS_ALLOWANCE_SECONDS
            + (frames - 1) * s.EXTRA_FRAME_PASS_SECONDS
        )
        assert pass_seconds <= s.unseen_run_gap_seconds(frames)
    assert s.LIVENESS_BOUND_MAX_SECONDS == 2 * s.unseen_run_gap_seconds(4)


# -- startup ordering still holds --------------------------------------------------------------


def _report(program, key, value):
    return (program, {"widths": {key: value}})


def test_startup_width_order_passes_and_fails_with_wide_values():
    # A fleet wider than one guardian's frame limit is executor + guardian pairs.
    limit = salad_safety_service.MAX_OPEN_BILLABLE_FRAMES_LIMIT
    ok = width_finding(
        [
            _report("serve", "salad_max_concurrent_routes", 6),
            _report("salad-executor", "max_concurrent_paid_routes", 3),
            _report("salad-executor", "max_concurrent_paid_routes", 3),
            _report("salad-guardian", "max_open_billable_frames", 4),
            _report("salad-guardian", "max_open_billable_frames", 4),
        ]
    )
    assert ok.status == "ok"
    # One executor uses one guardian, so one executor set wider than the limit never runs past it.
    wide = width_finding(
        [
            _report("serve", "salad_max_concurrent_routes", limit + 2),
            _report("salad-executor", "max_concurrent_paid_routes", limit + 2),
            _report("salad-guardian", "max_open_billable_frames", limit),
            _report("salad-guardian", "max_open_billable_frames", limit),
        ]
    )
    assert wide.status == "warn"
    assert "executor and guardian pairs" in wide.summary
    assert wide.detail["executor_wider_than_one_guardian"] == [limit + 2]
    bad = width_finding(
        [
            _report("serve", "salad_max_concurrent_routes", 4),
            _report("salad-executor", "max_concurrent_paid_routes", 8),
            _report("salad-guardian", "max_open_billable_frames", 4),
        ]
    )
    assert bad.status == "fail" and "max_concurrent_paid_routes (8)" in bad.summary


# -- 3. campaign limit: raise and lower ----------------------------------------------------------


def _project_limit(s, value):
    s.env.execute("UPDATE execution_project_limits SET max_concurrency=?", value)


def test_an_agent_only_lowers_and_a_person_raises_with_an_audit_event(tmp_path):
    """ADR 0281: even a limit the agent set itself is raised only by a person."""
    s = Steer(tmp_path, stages=("a", "b", "c"))
    _project_limit(s, 4)
    first = s.call("limit_campaign_concurrency", max_concurrent_stages=1)
    assert first["direction"] == "lower"
    with pytest.raises(Forbidden, match="a person raises limits") as refused:
        s.call("limit_campaign_concurrency", max_concurrent_stages=3)
    assert refused.value.code == "agent_cap_concurrency"
    raised = s.call("limit_campaign_concurrency", actor=s.env.human(), max_concurrent_stages=3)
    assert raised["direction"] == "raise" and raised["previous_max_concurrent_stages"] == 1
    assert raised["raise_ceiling"]["value"] == 4
    assert raised["raise_ceiling"]["layer"] == "project"
    lowered = s.call("limit_campaign_concurrency", max_concurrent_stages=2)
    assert lowered["direction"] == "lower"
    events = [e["payload"] for e in s.events("campaign.concurrency_limited")]
    assert [(e["from"], e["to"], e["direction"], e["actor_kind"]) for e in events] == [
        (None, 1, "lower", "agent"),
        (1, 3, "raise", "human"),
        (3, 2, "lower", "agent"),
    ]
    assert all(e["reason"] == "because" and e["ceiling_layer"] for e in events)


def test_person_set_limit_is_raised_only_by_a_person(tmp_path):
    s = Steer(tmp_path, stages=("a", "b", "c"))
    _project_limit(s, 4)
    human = s.env.human()
    s.call("limit_campaign_concurrency", actor=human, max_concurrent_stages=2)
    with pytest.raises(Forbidden, match="a person raises limits"):
        s.call("limit_campaign_concurrency", max_concurrent_stages=3)
    s.call("limit_campaign_concurrency", actor=human, max_concurrent_stages=1)
    raised = s.call("limit_campaign_concurrency", actor=human, max_concurrent_stages=4)
    assert raised["direction"] == "raise"
    kinds = [e["payload"]["actor_kind"] for e in s.events("campaign.concurrency_limited")]
    assert kinds == ["human", "human", "human"]


def test_an_agent_cannot_raise_even_back_to_a_persons_value_after_lowering(tmp_path):
    s = Steer(tmp_path, stages=("a", "b", "c"))
    _project_limit(s, 8)
    human = s.env.human()
    s.call("limit_campaign_concurrency", actor=human, max_concurrent_stages=2)
    # Lowering is open to the agent; raising back (ADR 0281), or past it, is a person's.
    s.call("limit_campaign_concurrency", max_concurrent_stages=1)
    for wanted in (2, 8):
        with pytest.raises(Forbidden, match="a person raises limits"):
            s.call("limit_campaign_concurrency", max_concurrent_stages=wanted)
    raised = s.call("limit_campaign_concurrency", actor=human, max_concurrent_stages=8)
    assert raised["direction"] == "raise" and raised["max_concurrent_stages"] == 8
    kinds = [e["payload"]["actor_kind"] for e in s.events("campaign.concurrency_limited")]
    assert kinds == ["human", "agent", "human"]


def _limit_events(rows):
    """A bare events + principals pair holding ``campaign.concurrency_limited`` rows."""
    import sqlite3

    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute("CREATE TABLE principals (id TEXT PRIMARY KEY, role TEXT)")
    connection.execute(
        """CREATE TABLE events (cursor INTEGER PRIMARY KEY, event_type TEXT, project_id TEXT,
        actor_principal_id TEXT, payload_json TEXT)"""
    )
    connection.executemany(
        "INSERT INTO principals VALUES (?,?)", [("h", "human"), ("a", "agent"), ("x", "viewer")]
    )
    for principal, payload in rows:
        connection.execute(
            "INSERT INTO events (event_type, project_id, actor_principal_id, payload_json) "
            "VALUES (?,?,?,?)",
            (
                campaign_limits.LIMIT_EVENT,
                "p",
                principal,
                json.dumps({"campaign_id": "c", **payload}),
            ),
        )
    return connection


def test_the_person_cap_is_the_latest_person_value_and_fails_closed_when_unknown():
    campaign = {"id": "c", "project_id": "p"}

    def cap(rows):
        return campaign_limits.person_limit_cap(_limit_events(rows), campaign)

    assert cap([]) == (True, None)
    assert cap([("a", {"to": 1, "actor_kind": "agent"})]) == (True, None)
    assert cap(
        [
            ("h", {"to": 4, "actor_kind": "human"}),
            ("h", {"to": 2, "actor_kind": "human"}),
            ("a", {"to": 1, "actor_kind": "agent"}),
        ]
    ) == (True, 2)
    # The recording principal's role when actor_kind is absent (older events).
    assert cap([("h", {"to": 3}), ("a", {"to": 1})]) == (True, 3)
    # Fail closed: a setter that cannot be resolved, or a person's value that is not a count.
    assert cap([("x", {"to": 3}), ("a", {"to": 1, "actor_kind": "agent"})])[0] is False
    assert cap([("h", {"to": "3", "actor_kind": "human"})])[0] is False
    assert cap([("h", {"actor_kind": "human"})])[0] is False


def test_every_set_is_checked_against_the_ceiling_a_first_limit_included(tmp_path):
    s = Steer(tmp_path, stages=("a", "b", "c"))
    _project_limit(s, 2)
    with pytest.raises(ConcurrencyAboveCeiling, match="project limit of 2"):
        s.call("limit_campaign_concurrency", max_concurrent_stages=64)
    assert s.events("campaign.concurrency_limited") == []
    assert s.call("limit_campaign_concurrency", max_concurrent_stages=2)["direction"] == "lower"


def test_raise_above_the_project_or_operator_layer_is_refused_naming_it(tmp_path):
    s = Steer(tmp_path, stages=("a", "b", "c"))
    _project_limit(s, 2)
    human = s.env.human()
    s.call("limit_campaign_concurrency", max_concurrent_stages=1)
    with pytest.raises(ConcurrencyAboveCeiling, match="project limit of 2"):
        s.call("limit_campaign_concurrency", actor=human, max_concurrent_stages=3)
    _project_limit(s, 20)  # above the operator's default ceiling of 8
    with pytest.raises(ConcurrencyAboveCeiling, match="operator_project_ceiling limit of 8"):
        s.call("limit_campaign_concurrency", actor=human, max_concurrent_stages=9)
    raised = s.call("limit_campaign_concurrency", actor=human, max_concurrent_stages=8)
    assert raised["direction"] == "raise"
    with pytest.raises(Conflict, match="already 8"):
        s.call("limit_campaign_concurrency", actor=human, max_concurrent_stages=8)


def test_all_salad_campaign_raise_is_bounded_by_the_route_width(tmp_path, monkeypatch):
    s = Steer(tmp_path, stages=("a", "b", "c"))
    _project_limit(s, 8)
    monkeypatch.setattr(campaign_limits, "salad_use", lambda campaign: (True, True))
    monkeypatch.setattr(campaign_limits, "salad_route_width", lambda: 3)
    human = s.env.human()
    s.call("limit_campaign_concurrency", max_concurrent_stages=1)
    with pytest.raises(ConcurrencyAboveCeiling, match="control_route_width limit of 3"):
        s.call("limit_campaign_concurrency", actor=human, max_concurrent_stages=4)
    # A mixed campaign is not bounded by the Salad width.
    monkeypatch.setattr(campaign_limits, "salad_use", lambda campaign: (True, False))
    raised = s.call("limit_campaign_concurrency", actor=human, max_concurrent_stages=4)
    assert raised["direction"] == "raise"


def test_an_agent_raise_is_refused_whatever_the_setter_records_say(tmp_path):
    """ADR 0281: the setter no longer decides an agent's raise (an old event without
    ``actor_kind``, or none at all, still refuses it); a person still raises."""
    s = Steer(tmp_path, stages=("a", "b", "c"))
    _project_limit(s, 4)
    s.call("limit_campaign_concurrency", max_concurrent_stages=1)
    s.env.execute(
        "UPDATE events SET payload_json=json_remove(payload_json,'$.actor_kind') "
        "WHERE event_type='campaign.concurrency_limited'"
    )
    with pytest.raises(Forbidden, match="a person raises limits"):
        s.call("limit_campaign_concurrency", max_concurrent_stages=2)
    s.env.execute("DELETE FROM events WHERE event_type='campaign.concurrency_limited'")
    with pytest.raises(Forbidden, match="a person raises limits"):
        s.call("limit_campaign_concurrency", max_concurrent_stages=3)
    assert s.call("limit_campaign_concurrency", actor=s.env.human(), max_concurrent_stages=3)


def test_a_replayed_raise_acts_once(tmp_path):
    s = Steer(tmp_path, stages=("a", "b"))
    _project_limit(s, 4)
    s.call("limit_campaign_concurrency", max_concurrent_stages=1)
    body = {"expected_revision": s.revision(), "reason": "r", "max_concurrent_stages": 2}
    digest = canonical_digest(body)
    human = s.env.human()  # ADR 0281: a person raises
    first = s.env.store.limit_campaign_concurrency(human, s.cid, "same", digest, body)
    second = s.env.store.limit_campaign_concurrency(human, s.cid, "same", digest, body)
    assert first == second and first[1]["direction"] == "raise"
    assert len(s.events("campaign.concurrency_limited")) == 2


# -- 5. the effective-limits view ---------------------------------------------------------------


def test_effective_limits_view_names_every_layer_and_takes_no_write(tmp_path, monkeypatch):
    from tessera_control import campaign_steering
    from tessera_control.store import _connect as real_connect

    s = Steer(tmp_path, stages=("a", "b", "c"))
    _project_limit(s, 3)
    s.call("limit_campaign_concurrency", max_concurrent_stages=2)
    statements: list[str] = []

    def traced(path):
        connection = real_connect(path)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(campaign_steering, "_connect", traced)
    view = s.env.store.campaign_concurrency_limits(s.agent, s.cid)
    layers = {layer["layer"]: layer for layer in view["layers"]}
    assert layers["campaign"]["value"] == 2 and layers["campaign"]["set_by"] == "agent"
    assert layers["project"]["value"] == 3
    assert layers["operator_project_ceiling"]["value"] == 8
    assert view["binding_layer"] == "campaign" and view["effective_limit"] == 2
    assert view["campaign_limit_bounds"] == {
        "minimum": 1,
        "maximum": 3,
        "maximum_set_by": "project",
    }
    assert view["in_flight"]["campaign_stages"] == 0
    assert statements, "the trace saw the view's reads"
    # A deferred BEGIN (the credential check's read snapshot) takes no write lock; an
    # IMMEDIATE/EXCLUSIVE transaction or any data write would.
    writes = [
        q
        for q in statements
        if q.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "REPLACE"))
        or "IMMEDIATE" in q.upper()
        or "EXCLUSIVE" in q.upper()
    ]
    assert writes == []


def test_effective_limits_view_over_http_and_set_limit_422(tmp_path):
    from fastapi.testclient import TestClient

    from tessera_control.api import create_app

    s = Steer(tmp_path, stages=("a", "b"))
    _project_limit(s, 2)
    client = TestClient(create_app(s.env.state))
    headers = {
        "Authorization": "Bearer synthetic-steerer-token-" + "x" * 30,
        "X-Agent-Destination": "planner.local",
    }
    read = client.get(f"/campaigns/{s.cid}/concurrency-limits", headers=headers)
    assert read.status_code == 200, read.text
    assert read.json()["binding_layer"] == "project"
    body = {"expected_revision": s.revision(), "max_concurrent_stages": 5, "reason": "wider"}
    refused = client.post(
        f"/campaigns/{s.cid}/concurrency-limit",
        json=body,
        headers={**headers, "Idempotency-Key": "k-422"},
    )
    assert refused.status_code == 422 and "project limit of 2" in refused.json()["detail"]
    s.call("limit_campaign_concurrency", max_concurrent_stages=1)
    read = client.get(f"/campaigns/{s.cid}/concurrency-limits", headers=headers)
    assert read.json()["binding_layer"] == "campaign"
    body = {"expected_revision": s.revision(), "max_concurrent_stages": 2, "reason": "wider"}
    raised = client.post(
        f"/campaigns/{s.cid}/concurrency-limit",
        json=body,
        headers={**headers, "Idempotency-Key": "k-403"},
    )
    # ADR 0281: an agent's raise is 403 with a stable code.
    assert raised.status_code == 403
    assert raised.json()["code"] == "agent_cap_concurrency"


# -- CLI ---------------------------------------------------------------------------------------


class _CliTransport:
    calls: typing.ClassVar[list[tuple]] = []

    def __init__(self, origin, authorization):
        pass

    def __call__(self, method, path, body=None, key=None):
        _CliTransport.calls.append((method, path, body, key))
        if method == "GET" and path == "/campaigns/cmp_1":
            return 200, {"id": "cmp_1", "revision": 7}
        return 200, {"ok": True}


def test_cli_limits_reads_and_set_limit_posts_with_the_current_revision(tmp_path, capsys):
    from tessera_control import cli

    header = tmp_path / "owner.header"
    header.write_text("Authorization: Bearer synthetic-owner\n")
    header.chmod(0o600)
    _CliTransport.calls = []
    common = ["--campaign-id", "cmp_1", "--owner-header", str(header)]
    arguments = cli.parser().parse_args(["campaign", "limits", *common])
    assert cli.run_campaign(arguments, _CliTransport) == 0
    assert _CliTransport.calls == [("GET", "/campaigns/cmp_1/concurrency-limits", None, None)]
    _CliTransport.calls = []
    arguments = cli.parser().parse_args(
        [
            "campaign",
            "set-limit",
            *common,
            "--max-concurrent-stages",
            "3",
            "--reason",
            "wider",
            "--idempotency-key",
            "k1",
        ]
    )
    assert cli.run_campaign(arguments, _CliTransport) == 0
    assert _CliTransport.calls[-1] == (
        "POST",
        "/campaigns/cmp_1/concurrency-limit",
        {"expected_revision": 7, "max_concurrent_stages": 3, "reason": "wider"},
        "k1",
    )
    capsys.readouterr()
