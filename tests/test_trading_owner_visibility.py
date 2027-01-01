"""Who sees the owner-only fields of the Trading diagnostics: decided by the credential, never by
the automation label. Everything is synthetic."""

from __future__ import annotations

import contextlib
import json
import secrets
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from research_steering_fixtures import enrol_person
from tessera_trading import risk_regime, summary
from tessera_trading.contestants_surfaces import CONTESTANTS_PATH
from tessera_trading.exposure_surfaces import EXPOSURE_PATH
from tessera_trading.order_health_surfaces import ORDER_HEALTH_PATH
from tessera_trading.performance_surfaces import PERFORMANCE_PATH
from tessera_trading.policy_history_surfaces import POLICY_HISTORY_PATH
from tessera_trading.risk_limits_surfaces import RISK_LIMITS_PATH
from tessera_trading.risk_regime_surfaces import RISK_REGIME_PATH
from test_trading_exposure import _day
from test_trading_promotion_readiness import PLAN_REF, _configure
from test_trading_risk_regime import PLAN
from test_trading_summary import _agent, _dump, _instance, trading
from test_trading_tournament_commitments import Season

from tessera_control import smoke_credentials
from tessera_control.approval_trust import AUTOMATION_KEY, DESKTOP_OWNER_LABEL
from tessera_control.research_data_commands import ResearchDataStore
from tessera_control.store import Forbidden

__all__ = ["trading"]  # the shared fixture

LABEL = {"X-Tessera-Automation": DESKTOP_OWNER_LABEL}
IDENT, PLAN_DIGEST = PLAN_REF["experiment_ref"].split("@")


def _rails(body):
    return body["guardrails"]["max_gross_exposure"]["value"]


def _row(name):
    return lambda body: body["latest_paper_season"][name][0]["record_digest"]


# Each route, and one owner-only field of its answer.
ROUTES = {
    RISK_REGIME_PATH: _rails,
    RISK_LIMITS_PATH: lambda body: body["policy"]["digest"],
    POLICY_HISTORY_PATH: lambda body: body["policy"]["digest"],
    EXPOSURE_PATH: _row("books"),
    ORDER_HEALTH_PATH: _row("contestants"),
    PERFORMANCE_PATH: _row("contestants"),
    CONTESTANTS_PATH: _row("contestants"),
}


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def world(tmp_path, trading, monkeypatch):
    """An instance with a locked plan and one recorded paper day."""
    stages = [
        {"stage": "guard", "output": {"trimmed": False, "interventions": []}},
        {"stage": "paper_fill", "output": {"execution": {"orders": []}}},
        {"stage": "reconcile", "output": {"orders": 0}},
    ]
    season = Season(tmp_path / "data")
    with contextlib.closing(season.ledger):
        settings = {"guard_limits": {"max_gross": 1.0}, "starting_cash": 100.0}
        path = _day(
            season, {"N01": 2.0}, {"N01": 10.0}, stages=stages, inputs={"settings": settings}
        )
    record_digest = json.loads(path.read_bytes())["record_digest"]
    env, client = _instance(tmp_path)
    _configure(env, PLAN_REF)
    for module in (summary, risk_regime):
        monkeypatch.setattr(module, "locked_plan_extension", lambda _path: PLAN)
    name, value = (env.state / "owner.header").read_text().strip().split(": ", 1)
    expected = dict.fromkeys(ROUTES, record_digest)
    expected |= {RISK_REGIME_PATH: 0.8}
    expected |= dict.fromkeys((RISK_LIMITS_PATH, POLICY_HISTORY_PATH), PLAN_DIGEST)
    return env, client, {name: value}, expected


def _person(client, owner):
    token = secrets.token_urlsafe(32)
    enrol_person(client, owner, token)
    return _bearer(token)


def _session(client, owner, **fields):
    """A human session issued by the root owner credential (or another kind, by ``fields``)."""
    token = secrets.token_urlsafe(32)
    body = {
        "token": token,
        "kind": "human_session",
        "audience": "control",
        "expires_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
        **fields,
    }
    answer = client.post(
        "/credentials",
        headers={**owner, "Idempotency-Key": "session-" + token[:8]},
        json=body,
    )
    assert answer.status_code == 201, answer.text
    return _bearer(token)


def _approver(env):
    """The approver of a smoke grant: a project-bound human session issued by the root owner."""
    grant = smoke_credentials.issue(env.state, env.project["id"], "smoke.local")
    return _bearer(grant["approver_token"])


def _child_of(env, store, parent):
    """A live human session below ``parent``. No route issues one below a person, so it is stored
    directly."""
    token = secrets.token_urlsafe(32)
    now = datetime.now(UTC)
    with contextlib.closing(sqlite3.connect(env.state / "tessera.sqlite3")) as connection:
        with connection:
            smoke_credentials._insert_credential(
                connection,
                store.authenticate(parent["Authorization"].removeprefix("Bearer ")),
                kind="human_session",
                project_id=env.project["id"],
                token=token,
                expires_at=(now + timedelta(hours=1)).isoformat(),
                created_at=now.isoformat(),
            )
    return _bearer(token)


def _get(client, path, headers):
    answer = client.get(path, headers=headers)
    assert answer.status_code == 200, answer.text
    body = answer.json()
    body.pop("generated_at", None)
    return body


def test_the_owner_needs_no_label_and_nobody_else_gains_by_one(world):
    """One instance for all seven routes: building it takes longer than reading them."""
    env, client, owner, expected = world
    session, person, agent = _session(client, owner), _person(client, owner), _agent(env)
    for path, field in ROUTES.items():
        shown = _get(client, path, owner)
        assert field(shown) == expected[path], path
        assert shown == _get(client, path, {**owner, **LABEL}), path
        assert shown == _get(client, path, session), path

        reduced = _get(client, path, person)
        assert _get(client, path, {**person, **LABEL}) == reduced, path
        for body in (reduced, _get(client, path, agent)):
            assert field(body) is None, path
            text = json.dumps(body)
            assert IDENT not in text and str(expected[path]) not in text, path

        _label_refused(client, path, agent)

        for headers in ({}, LABEL, {**_bearer("x" * 43), **LABEL}):
            assert client.get(path, headers=headers).status_code == 401, path


def test_a_smoke_approver_and_a_persons_child_session_get_the_reduced_view(world):
    env, client, owner, _expected = world
    store = ResearchDataStore(env.state)
    person = _person(client, owner)
    approver, child = _approver(env), _child_of(env, store, person)
    below_approver = _child_of(env, store, approver)
    for path, field in ROUTES.items():
        reduced = _get(client, path, person)
        assert field(reduced) is None, path
        for headers in (approver, below_approver, child, {**child, **LABEL}):
            assert _get(client, path, headers) == reduced, path
        _label_refused(client, path, approver)


def test_the_owners_own_project_bound_session_reads_as_the_owner(world):
    """Being project-bound is not what reduces a smoke approver's view."""
    env, client, owner, expected = world
    session = _session(client, owner, project_id=env.project["id"])
    for path, field in ROUTES.items():
        assert field(_get(client, path, session)) == expected[path], path


SESSION_ROW = "(SELECT principal_id FROM credentials WHERE id=?)"


@pytest.mark.parametrize(
    "ended",
    [
        "UPDATE credentials SET expires_at='2026-01-01T00:00:00Z' WHERE id=?",
        f"UPDATE principals SET revoked_at='2026-01-01T00:00:00Z' WHERE id={SESSION_ROW}",
        "UPDATE credentials SET revoked_at='2026-01-01T00:00:00Z'"
        " WHERE id=(SELECT parent_id FROM credentials WHERE id=?)",
    ],
    ids=["expired", "principal-revoked", "root-revoked"],
)
def test_a_session_that_has_ended_gets_no_view(world, ended):
    env, client, owner, expected = world
    store = ResearchDataStore(env.state)
    session = _session(client, owner)
    actor = store.authenticate(session["Authorization"].removeprefix("Bearer "))
    assert _rails(_get(client, RISK_REGIME_PATH, session)) == expected[RISK_REGIME_PATH]
    env.execute(ended, actor["credential_id"])
    for path in ROUTES:
        for headers in (session, {**session, **LABEL}):
            assert client.get(path, headers=headers).status_code == 401, path
    with pytest.raises(Forbidden):  # also when it was authenticated before it ended
        store.reads_as_owner(actor)


def test_a_worker_token_gets_no_view(world):
    env, client, owner, _expected = world
    worker = _session(client, owner, kind="worker", audience="worker", project_id=env.project["id"])
    for path in ROUTES:
        assert client.get(path, headers=worker).status_code == 401, path
        _label_refused(client, path, worker)


def _label_refused(client, path, headers):
    """Core refuses the label of a credential that is not an owner principal before any route
    runs (ADR 0202): it gets no view at all."""
    answer = client.get(path, headers={**headers, **LABEL})
    assert answer.status_code == 403, path
    assert answer.json()["code"] == "automation_label_not_owner", path
    assert set(answer.json()) == {"code", "detail"}, path


def _actors(env, client, owner):
    store = ResearchDataStore(env.state)
    headers = {
        "owner": owner,
        "session": _session(client, owner),
        "person": _person(client, owner),
        "agent": _agent(env),
        "approver": _approver(env),
    }
    return store, {
        name: store.authenticate(value["Authorization"].removeprefix("Bearer "))
        for name, value in headers.items()
    }


def test_the_predicate_ignores_the_label_and_writes_nothing(world):
    env, client, owner, _expected = world
    store, actors = _actors(env, client, owner)
    before = _dump(env)
    for name, actor in actors.items():
        for labelled in (actor, {**actor, AUTOMATION_KEY: DESKTOP_OWNER_LABEL}):
            assert store.reads_as_owner(labelled) is (name in {"owner", "session"}), name
    assert _dump(env) == before


def test_the_decision_gate_still_needs_the_label(world):
    env, client, owner, _expected = world
    store, actors = _actors(env, client, owner)
    with pytest.raises(Forbidden, match="desktop-owner"):
        store.authorize(actors["owner"], "owner")
    assert store.authorize({**actors["owner"], AUTOMATION_KEY: DESKTOP_OWNER_LABEL}, "owner")


def test_a_credential_that_is_no_longer_live_is_refused_not_answered(world):
    env, client, owner, _expected = world
    store, actors = _actors(env, client, owner)
    env.execute(
        "UPDATE credentials SET revoked_at='2026-01-01T00:00:00Z' WHERE id=?",
        actors["session"]["credential_id"],
    )
    with pytest.raises(Forbidden):
        store.reads_as_owner(actors["session"])


def test_a_failed_check_is_raised(world, monkeypatch):
    env, client, owner, _expected = world
    store, actors = _actors(env, client, owner)

    def broken():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "_connect", broken)
    with pytest.raises(sqlite3.OperationalError):
        store.reads_as_owner(actors["owner"])


def test_a_failed_smoke_grant_lookup_is_raised(world, monkeypatch):
    env, client, owner, _expected = world
    store, actors = _actors(env, client, owner)

    def broken(_connection, _actor):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(smoke_credentials, "approver_grant", broken)
    for name in ("owner", "session", "approver"):
        with pytest.raises(sqlite3.OperationalError):
            store.reads_as_owner(actors[name])
