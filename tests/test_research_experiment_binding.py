"""Campaigns bind locked experiments; admission refuses a bad binding (ADR 0194)."""

from __future__ import annotations

import json
import uuid

import pytest
from campaign_runner_harness import World
from test_campaign_code_receipts import _grants_to, _spec, _stage

from tessera_control.campaign_models import parse_spec, spec_digest
from tessera_control.evaluation_models import reset_metric_categories
from tessera_control.research_experiments import (
    EXPERIMENT_KIND_MISMATCH,
    EXPERIMENT_MISSING,
    EXPERIMENT_NOT_LOCKED,
    EXPERIMENT_SUPERSEDED,
    ExperimentBindingRefused,
)
from tessera_control.research_modules import reset_modules
from tessera_control.store import Conflict

NOW = "2026-11-25T00:00:00Z"


@pytest.fixture(autouse=True)
def _clean():
    reset_modules()
    reset_metric_categories()
    yield
    reset_modules()
    reset_metric_categories()


def _experiment(env, kind="plan", statuses=("locked",), content=None):
    """Rows as the governed commands leave them (governance is tested elsewhere)."""
    experiment_id = "rexp_" + uuid.uuid4().hex
    env.execute(
        "INSERT INTO experiment_definitions VALUES (?,?,?,?,?,?)",
        experiment_id,
        kind,
        "t",
        "org_local",
        NOW,
        "p",
    )
    digests = []
    for number, status in enumerate(statuses, start=1):
        digest = uuid.uuid4().hex * 2
        decided = None if status == "proposed" else NOW
        env.execute(
            """INSERT INTO experiment_definition_versions
            (id, experiment_id, version, status, content_json, content_digest, proposal_digest,
             amends_version, reason, created_at, created_by, created_org_id, decided_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            "rexver_" + uuid.uuid4().hex,
            experiment_id,
            number,
            status,
            json.dumps({"extensions": {}, **(content or {})}),
            digest,
            digest,
            None if number == 1 else number - 1,
            None if number == 1 else "a reason for the change",
            NOW,
            "p",
            "org_local",
            decided,
        )
        digests.append(digest)
    return experiment_id, digests


def _bound(env, *bindings):
    return _spec(env, _stage(env)) | {"experiments": list(bindings)}


def _binding(experiment_id, digest, role="plan", **extra):
    return {"experiment_id": experiment_id, "content_digest": digest, "role": role, **extra}


def _world(tmp_path):
    world = World(tmp_path)
    _grants_to(world)
    return world


def test_absent_bindings_keep_existing_digests():
    from test_campaign_models_v2 import _spec2, _stage2
    from test_module_hook_compat import V2_DIGEST_V080

    spec = parse_spec(_spec2(_stage2("a")))
    assert "experiments" not in spec.model_dump(mode="json")
    assert spec_digest(spec) == V2_DIGEST_V080


def test_binding_shape_is_validated():
    from test_campaign_models_v2 import _spec2, _stage2

    experiment = "rexp_" + "a" * 32
    good = _binding(experiment, "b" * 64)
    bound = parse_spec(_spec2(_stage2("a"), experiments=[good]))
    dumped = bound.model_dump(mode="json")["experiments"]
    assert dumped == [{**good, "on_superseded": "refuse"}]
    assert spec_digest(bound) != spec_digest(parse_spec(_spec2(_stage2("a"))))
    for bad in (
        [good, good],  # the same experiment twice
        [_binding(experiment, "b" * 64, stage_keys=["a"])],  # stage keys on a pre-registration
        [_binding(experiment, "b" * 64, role="gate", stage_keys=["a"])],  # no gate_evidence on a
        [_binding("exp_x", "b" * 64)],
        [],
    ):
        with pytest.raises(ValueError):
            parse_spec(_spec2(_stage2("a"), experiments=bad))


def test_submit_admits_a_locked_current_experiment(tmp_path):
    env = _world(tmp_path).env
    experiment_id, (digest,) = _experiment(env)
    submitted = env.submit(spec=_bound(env, _binding(experiment_id, digest)))
    assert submitted["id"]


@pytest.mark.parametrize(
    ("statuses", "pick", "role", "extra", "code"),
    [
        (("proposed",), 0, "plan", {}, EXPERIMENT_NOT_LOCKED),
        (("rejected",), 0, "plan", {}, EXPERIMENT_NOT_LOCKED),
        (("locked", "locked"), 0, "plan", {}, EXPERIMENT_SUPERSEDED),
        (("locked",), 0, "gate", {}, EXPERIMENT_KIND_MISMATCH),
    ],
)
def test_submit_refuses_a_bad_binding(tmp_path, statuses, pick, role, extra, code):
    env = _world(tmp_path).env
    experiment_id, digests = _experiment(env, statuses=statuses)
    with pytest.raises(ExperimentBindingRefused) as refused:
        env.submit(spec=_bound(env, _binding(experiment_id, digests[pick], role=role, **extra)))
    assert refused.value.code == code
    assert isinstance(refused.value, Conflict)


def test_missing_experiment_and_superseded_allowed_by_policy(tmp_path):
    env = _world(tmp_path).env
    with pytest.raises(ExperimentBindingRefused) as missing:
        env.submit(spec=_bound(env, _binding("rexp_" + "0" * 32, "1" * 64)))
    assert missing.value.code == EXPERIMENT_MISSING
    experiment_id, digests = _experiment(env, statuses=("locked", "locked"))
    env.submit(spec=_bound(env, _binding(experiment_id, digests[0], on_superseded="allow")))


def test_approve_refuses_once_the_experiment_is_superseded(tmp_path):
    env = _world(tmp_path).env
    experiment_id, (digest,) = _experiment(env)
    submitted = env.submit(spec=_bound(env, _binding(experiment_id, digest)))
    _experiment_superseding(env, experiment_id)
    with pytest.raises(ExperimentBindingRefused) as refused:
        env.approve(submitted)
    assert refused.value.code == EXPERIMENT_SUPERSEDED


def test_delegated_approval_keeps_the_experiment_reason(tmp_path):
    from test_delegated_decisions import World as DelegatedWorld

    from tessera_control.delegated_decisions import DelegationRefused

    w = DelegatedWorld(tmp_path)
    _grants_to(w)
    experiment_id, (digest,) = _experiment(w.env)
    delegation = w.create()
    campaign = w.env.submit(spec=_bound(w.env, _binding(experiment_id, digest)))
    _experiment_superseding(w.env, experiment_id)
    with pytest.raises(DelegationRefused) as refused:
        w.approve(campaign, delegation)
    assert refused.value.reasons == [EXPERIMENT_SUPERSEDED]


def _experiment_superseding(env, experiment_id):
    env.execute(
        """INSERT INTO experiment_definition_versions
        (id, experiment_id, version, status, content_json, content_digest, proposal_digest,
         amends_version, reason, created_at, created_by, created_org_id, decided_at)
        VALUES (?,?,2,'locked','{}',?,?,1,'a reason for the change',?,?,?,?)""",
        "rexver_" + uuid.uuid4().hex,
        experiment_id,
        "d" * 64,
        "d" * 64,
        NOW,
        "p",
        "org_local",
        NOW,
    )


@pytest.mark.parametrize("code", [EXPERIMENT_SUPERSEDED, EXPERIMENT_NOT_LOCKED])
def test_a_standing_start_refuses_with_the_experiment_code(tmp_path, monkeypatch, code):
    from test_campaign_standing import Sched

    from tessera_control import campaign_store

    sched = Sched(tmp_path)
    standing = sched.create()

    def refuse(connection, spec):
        raise ExperimentBindingRefused(code, "test")

    monkeypatch.setattr(campaign_store, "check_spec_experiments", refuse)
    sched.tick(2)
    assert sched.starts(standing["id"]) == []
    assert code in sched.refusals(standing["id"])


# -- review 2: experiment-backed required checks (D-4, H-5) and M-1 -------------------------


def _content_experiment(env, kind, content):
    experiment_id, (digest,) = _experiment(env, kind=kind, content={"kind": kind, **content})
    return experiment_id, digest


def _spec_ns(bindings, stages=(), module_id=None):
    from types import SimpleNamespace as NS

    return NS(
        module_id=module_id,
        experiments=[
            NS(
                experiment_id=b[0],
                content_digest=b[1],
                role=b[2],
                stage_keys=b[3] if len(b) > 3 else None,
                on_superseded="refuse",
            )
            for b in bindings
        ],
        stages=[
            NS(key=key, gate_evidence=NS(metrics=[NS(name=name) for name in names]))
            for key, names in stages
        ],
    )


def test_kill_rule_needs_the_module_plan_with_kill_conditions(tmp_path, monkeypatch):
    from tessera_control import research_module_state
    from tessera_control.research_checks import RequiredCheckRefused
    from tessera_control.research_experiment_checks import verify_kill_rule

    env = _world(tmp_path).env
    kill = [{"metric": "trading.net_sharpe", "comparison": "le", "threshold": 0}]
    plan, digest = _content_experiment(env, "plan", {"kill_conditions": kill})
    bare, bare_digest = _content_experiment(env, "plan", {})
    from tessera_control.store import _connect

    connection = _connect(env.state / "tessera.sqlite3")
    try:

        def reason(spec):
            with pytest.raises(RequiredCheckRefused) as refused:
                verify_kill_rule(connection, spec)
            return str(refused.value).split(": ")[2]

        assert reason(_spec_ns([])) == "plan_not_bound"
        assert reason(_spec_ns([(bare, bare_digest, "plan")])) == "kill_conditions_missing"
        verify_kill_rule(connection, _spec_ns([(plan, digest, "plan")]))
        monkeypatch.setattr(
            research_module_state,
            "enabled_rows",
            lambda c: [
                {
                    "module_id": "tessera.trading",
                    "enabled": True,
                    "config": {"experiment_ref": f"{bare}@{bare_digest}"},
                }
            ],
        )
        spec = _spec_ns([(plan, digest, "plan")], module_id="tessera.trading")
        assert reason(spec) == "plan_not_module_plan"
    finally:
        connection.close()


def test_beat_baseline_and_null_needs_measured_criteria(tmp_path):
    from tessera_control.research_checks import RequiredCheckRefused
    from tessera_control.research_experiment_checks import verify_beat_baseline_and_null
    from tessera_control.store import _connect

    env = _world(tmp_path).env
    criteria = [
        {"metric": "lift_vs_baseline", "comparison": "gt", "threshold": 0, "stage_key": "score"},
        {"metric": "lift_vs_null", "comparison": "gt", "threshold": 0},
    ]
    gate, digest = _content_experiment(env, "gate", {"criteria": criteria})
    loose, loose_digest = _content_experiment(env, "gate", {})
    connection = _connect(env.state / "tessera.sqlite3")
    try:

        def reason(spec):
            with pytest.raises(RequiredCheckRefused) as refused:
                verify_beat_baseline_and_null(connection, spec)
            return str(refused.value).split(": ")[2]

        assert reason(_spec_ns([])) == "gate_not_bound"
        assert reason(_spec_ns([(loose, loose_digest, "gate")])) == "criteria_missing"
        half = _spec_ns(
            [(gate, digest, "gate", ["score"])], stages=[("score", ["lift_vs_baseline"])]
        )
        assert reason(half) == "criteria_unmeasured"
        full = _spec_ns(
            [(gate, digest, "gate", ["score"])],
            stages=[("score", ["lift_vs_baseline", "lift_vs_null"])],
        )
        verify_beat_baseline_and_null(connection, full)
    finally:
        connection.close()


def test_delegated_approval_of_a_superseded_allow_binding_escalates(tmp_path):
    from test_delegated_decisions import World as DelegatedWorld

    from tessera_control.delegated_decisions import DelegationRefused
    from tessera_control.research_experiments import SUPERSEDED_ALLOW_NEEDS_OWNER

    w = DelegatedWorld(tmp_path)
    _grants_to(w)
    experiment_id, digests = _experiment(w.env, statuses=("locked", "locked"))
    delegation = w.create()
    campaign = w.env.submit(
        spec=_bound(w.env, _binding(experiment_id, digests[0], on_superseded="allow"))
    )
    with pytest.raises(DelegationRefused) as refused:
        w.approve(campaign, delegation)
    assert refused.value.reasons == [SUPERSEDED_ALLOW_NEEDS_OWNER]
