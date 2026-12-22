"""Holdout statistic typing and per-opening limits (ADR 0343).

Synthetic fixtures only: core runs these on the synthetic research module (``plan_sealed_inputs``
and ``split_policy``), never on ``tessera_trading``; the Trading plan model's own checks are in
``test_trading_plan_optional_fields.py``.
"""

from __future__ import annotations

import json
import sqlite3

import pytest
from campaign_runner_harness import dump
from test_campaign_holdout import (
    PLANNED_SCOPE,
    _check,
    _claims,
    _final_attempts,
    _labels,
    _pinned,
    _relock,
    _spec,
    _world,
)

from tessera_control import campaign_store
from tessera_control.campaign_models import normalize, parse_spec
from tessera_control.store import Conflict, _connect

STATISTIC = {"metric": "test_score", "model_inputs": ["chosen"]}


@pytest.fixture(autouse=True)
def _modules():
    from tessera_control.research_modules import reset_modules

    reset_modules()
    yield
    reset_modules()


def _holdout(labels, statistic=STATISTIC, scope=PLANNED_SCOPE) -> dict:
    from test_research_split_checks import PLAN

    holdout = {
        **PLAN["sealed_holdout"],
        "snapshot": {"snapshot_id": labels[0], "digest": labels[1]},
        "claim_scope": scope,
    }
    if statistic is not None:
        holdout["statistic"] = statistic
    return holdout


def _stat_world(tmp_path, statistic=STATISTIC):
    """An enabled synthetic module whose locked plan pins a private labels snapshot, with a
    claim scope and (unless ``None``) a holdout statistic. ``recorded`` carries the config
    digest a pinned spec names."""
    from test_research_split_checks import _enable_synthetic

    world = _world(tmp_path)
    labels = _labels(world)
    recorded, config_digest, ref = _enable_synthetic(
        world.env, sealed_holdout=_holdout(labels, statistic)
    )
    world.config_digest = config_digest
    return world, labels, recorded, ref


def _planned(world, labels, recorded, **kwargs) -> dict:
    """A spec pinned to the synthetic module, its digest and the enabled config's digest."""
    spec = _pinned(world.env, labels, recorded, **kwargs)
    spec["config_digest"] = world.config_digest
    return spec


def _bypass_admission(monkeypatch) -> None:
    """A strict planned campaign cannot be admitted today (ADR 0343 "Dependency"): only the
    holdout checks are under test, so the required-check chain is stubbed."""
    monkeypatch.setattr(campaign_store, "check_required_checks", lambda *_args: None)
    monkeypatch.setattr(campaign_store, "check_spec_availability", lambda *_args: None)


def _final(spec: dict) -> dict:
    return spec["stages"][1]


def _retype(monkeypatch, statistic: dict) -> None:
    """Make the current plan declare ``statistic`` under the same config digest.

    A real relock (``_relock``) binds the module to a new config digest, so a spec pinned to
    the earlier one stops first at ``module_config_digest_mismatch`` (submit, approval and the
    runner's pin check). Only the holdout check is under test here, so the statistic reaches
    core through the ``split_policy`` hook instead."""
    import synthetic_research_module

    real = synthetic_research_module.split_policy

    def retyped(config=None, *, resolve=None):
        policy = real(config, resolve=resolve)
        policy["holdout"]["statistic"] = statistic
        return policy

    monkeypatch.setattr(synthetic_research_module, "split_policy", retyped)


def _problem(world, spec: dict):
    from tessera_control.campaign_holdout import plan_claim_problem

    normal = normalize(parse_spec(spec))
    connection = _connect(world.env.state / "tessera.sqlite3")
    try:
        return plan_claim_problem(connection, normal, normal.stage("final"))
    finally:
        connection.close()


# -- the plan field -------------------------------------------------------------------------


def test_plan_without_statistic_keeps_digest_and_split_policy(tmp_path):
    from synthetic_module_fixture import synthetic, synthetic_plan_content
    from test_research_split_checks import _enable_synthetic

    from tessera_control.research_split_checks import declared_split_policy
    from tessera_control.store import canonical_digest

    module = synthetic()
    pin = {"snapshot_id": "snap_example", "digest": "a" * 64}
    base = synthetic_plan_content()
    holdout = {**base["sealed_holdout"], "snapshot": pin, "claim_scope": PLANNED_SCOPE}
    plain = module.SyntheticExperiment.model_validate({**base, "sealed_holdout": holdout})
    explicit = module.SyntheticExperiment.model_validate(
        {**base, "sealed_holdout": {**holdout, "statistic": None}}
    )
    assert plain.model_dump(mode="json") == explicit.model_dump(mode="json")
    assert "statistic" not in plain.model_dump(mode="json")["sealed_holdout"]
    assert canonical_digest(plain.model_dump(mode="json")) == canonical_digest(
        explicit.model_dump(mode="json")
    )
    dumped = plain.model_dump(mode="json")
    policy = module.split_policy(
        {"experiment_ref": "rexp_" + "0" * 32 + "@" + "0" * 64}, resolve=lambda *_: dumped
    )
    assert "statistic" not in policy["holdout"]

    world = _world(tmp_path)
    labels = _labels(world)
    _enable_synthetic(world.env, sealed_holdout=_holdout(labels, statistic=None))
    connection = _connect(world.env.state / "tessera.sqlite3")
    try:
        assert declared_split_policy(connection, "tessera.synthetic")["holdout_statistic"] is None
    finally:
        connection.close()


def test_statistic_requires_claim_scope():
    from synthetic_module_fixture import synthetic, synthetic_plan_content

    module = synthetic()
    base = synthetic_plan_content()
    pin = {"snapshot_id": "snap_example", "digest": "a" * 64}
    holdout = {**base["sealed_holdout"], "snapshot": pin, "statistic": STATISTIC}
    with pytest.raises(ValueError, match="statistic requires sealed_holdout.claim_scope"):
        module.SyntheticExperiment.model_validate({**base, "sealed_holdout": holdout})
    scoped = {**holdout, "claim_scope": PLANNED_SCOPE}
    dumped = module.SyntheticExperiment.model_validate({**base, "sealed_holdout": scoped})
    # An empty report dumps as an omitted one.
    assert dumped.model_dump(mode="json")["sealed_holdout"]["statistic"] == STATISTIC
    empty = {**scoped, "statistic": {**STATISTIC, "report": []}}
    assert module.SyntheticExperiment.model_validate({**base, "sealed_holdout": empty}).model_dump(
        mode="json"
    ) == dumped.model_dump(mode="json")


def test_a_malformed_statistic_authorises_no_claim(tmp_path, monkeypatch):
    """Fail closed: a hook statistic core cannot read refuses as ``holdout_claim_not_planned``."""
    import synthetic_research_module

    world, labels, recorded, _ = _stat_world(tmp_path)
    spec = _planned(world, labels, recorded)
    assert _check(world, spec) is None
    real = synthetic_research_module.split_policy

    def broken(config=None, *, resolve=None):
        policy = real(config, resolve=resolve)
        policy["holdout"]["statistic"] = {"metric": "test_score", "model_inputs": []}
        return policy

    monkeypatch.setattr(synthetic_research_module, "split_policy", broken)
    assert _check(world, spec) == "holdout_claim_not_planned"


# -- the per-opening checks -----------------------------------------------------------------


def test_extra_metric_is_refused_at_submit_and_approval(tmp_path, monkeypatch):
    world, labels, recorded, _ = _stat_world(tmp_path)
    spec = _planned(world, labels, recorded)
    assert _check(world, spec) is None
    extra = dict(_final(spec))
    extra["metrics"] = [
        *extra["metrics"],
        {"name": "per_model_score", "path": "data.json", "json_pointer": "/other"},
    ]
    spec["stages"][1] = extra
    # check_unclaimed is the submit and approval check (approval passes its campaign id).
    assert _check(world, spec) == "holdout_statistic_not_planned"
    assert _check(world, spec, "campaign_x") == "holdout_statistic_not_planned"
    # Through the store's submit: a Conflict (HTTP 409) carrying the code.
    _bypass_admission(monkeypatch)
    from test_campaign_holdout import _submit

    with pytest.raises(Conflict) as raised:
        _submit(world.env, spec, "extra-metric")
    assert getattr(raised.value, "code", None) == "holdout_statistic_not_planned"
    assert str(raised.value).startswith("holdout_statistic_not_planned:")


def test_extra_metric_is_refused_at_approval_after_a_retype(tmp_path, monkeypatch):
    """Submitted under a plan without ``statistic``; the plan then declares one that bounds the
    opening, so approval refuses with a 409 carrying the code."""
    _bypass_admission(monkeypatch)
    world, labels, recorded, _ = _stat_world(tmp_path, statistic=None)
    spec = _planned(world, labels, recorded)
    submitted = world.env.submit(spec=spec)
    _retype(monkeypatch, {"metric": "other_score", "model_inputs": ["chosen"]})
    with pytest.raises(Conflict) as raised:
        world.env.approve(submitted)
    assert getattr(raised.value, "code", None) == "holdout_statistic_not_planned"


def test_missing_statistic_metric_is_refused(tmp_path):
    world, labels, recorded, _ = _stat_world(
        tmp_path, statistic={"metric": "holdout_net_sharpe", "model_inputs": ["chosen"]}
    )
    spec = _planned(world, labels, recorded)
    assert _check(world, spec) == "holdout_statistic_not_planned"
    code, reason = _problem(world, spec)
    assert code == "holdout_statistic_not_planned" and "holdout_net_sharpe" in reason


def test_a_missing_report_metric_is_refused_and_the_full_set_is_admitted(tmp_path):
    statistic = {**STATISTIC, "report": ["test_periods"]}
    world, labels, recorded, _ = _stat_world(tmp_path, statistic=statistic)
    spec = _planned(world, labels, recorded)
    assert _check(world, spec) == "holdout_statistic_not_planned"
    final = dict(_final(spec))
    final["metrics"] = [
        *final["metrics"],
        {"name": "test_periods", "path": "data.json", "json_pointer": "/periods"},
    ]
    spec["stages"][1] = final
    assert _check(world, spec) is None


@pytest.mark.parametrize(
    "statistic", [STATISTIC, {**STATISTIC, "metric": "x_score", "report": ["test_score"]}]
)
def test_an_optional_planned_metric_is_refused_at_submit(tmp_path, monkeypatch, statistic):
    """P1-1: a planned metric (the statistic's or a report one) declared ``required: false``
    could be absent when the stage succeeds, so a typed claim would close without its number."""
    world, labels, recorded, _ = _stat_world(tmp_path, statistic=statistic)
    spec = _planned(world, labels, recorded)
    final = dict(_final(spec))
    final["metrics"] = [
        {**final["metrics"][0], "required": False},
        *(
            [{"name": "x_score", "path": "data.json", "json_pointer": "/x"}]
            if statistic["metric"] == "x_score"
            else []
        ),
    ]
    spec["stages"][1] = final
    code, reason = _problem(world, spec)
    assert code == "holdout_statistic_not_planned"
    assert "['test_score']" in reason and "required: false" in reason
    assert _check(world, spec) == "holdout_statistic_not_planned"
    _bypass_admission(monkeypatch)
    from test_campaign_holdout import _submit

    with pytest.raises(Conflict) as raised:
        _submit(world.env, spec, "optional-metric")
    assert getattr(raised.value, "code", None) == "holdout_statistic_not_planned"
    # Explicitly required is admitted.
    final["metrics"][0] = {**final["metrics"][0], "required": True}
    assert _check(world, spec) is None


def test_a_model_input_holding_several_files_is_refused(tmp_path):
    """P2-2: a model input names exactly one content digest at the opening."""
    world, labels, recorded, _ = _stat_world(tmp_path)
    spec = _planned(world, labels, recorded)
    select = dict(spec["stages"][0])
    select["outputs"] = [
        *select["outputs"],
        {"name": "extra", "path": "extra.json", "kind": "metrics", "max_bytes": 1024},
    ]
    spec["stages"][0] = select
    assert _check(world, spec) is None  # one output path read: admitted
    final = dict(_final(spec))
    final["inputs"] = [
        {**final["inputs"][0], "outputs": ["result", "extra"]},
        *final["inputs"][1:],
    ]
    spec["stages"][1] = final
    code, reason = _problem(world, spec)
    assert code == "holdout_inputs_not_planned" and "['chosen']" in reason
    assert "exactly one file" in reason
    assert _check(world, spec) == "holdout_inputs_not_planned"


def test_unplanned_input_is_refused(tmp_path, monkeypatch):
    import synthetic_research_module
    from test_campaign_holdout import _code

    world, labels, recorded, _ = _stat_world(tmp_path)
    spec = _planned(world, labels, recorded)
    final = dict(_final(spec))
    final["inputs"] = [*final["inputs"], _code(world.env)]
    spec["stages"][1] = final
    assert _check(world, spec) == "holdout_inputs_not_planned"
    # An input whose digest the plan pins is allowed beside the model inputs.
    monkeypatch.setattr(
        synthetic_research_module,
        "gate_pinned_inputs",
        lambda config=None, *, resolve=None: {"scorer_code": world.env.snapshot_digest},
        raising=False,
    )
    assert _check(world, spec) is None
    # A model input the plan names but the stage lacks is refused too.
    _relock(world, _holdout(labels, {"metric": "test_score", "model_inputs": ["chosen", "b"]}))
    code, reason = _problem(world, spec)
    assert code == "holdout_inputs_not_planned" and "missing: ['b']" in reason
    # The holdout input itself is never a model input (named as such, not "missing: []").
    _relock(world, _holdout(labels, {"metric": "test_score", "model_inputs": ["labels"]}))
    code, reason = _problem(world, spec)
    assert code == "holdout_inputs_not_planned"
    assert "holdout input 'labels' is named as one of the plan's model inputs" in reason
    assert "missing: []" not in reason


def test_unreadable_pinned_inputs_authorise_no_claim(tmp_path, monkeypatch):
    import synthetic_research_module

    world, labels, recorded, _ = _stat_world(tmp_path)

    def broken(config=None, *, resolve=None):
        raise RuntimeError("unreadable")

    monkeypatch.setattr(synthetic_research_module, "gate_pinned_inputs", broken, raising=False)
    assert _check(world, _planned(world, labels, recorded)) == "holdout_claim_not_planned"


def test_release_recheck_fails_attempt_with_sealed_partition(tmp_path, monkeypatch):
    _bypass_admission(monkeypatch)
    world, labels, recorded, _ = _stat_world(tmp_path, statistic=None)
    campaign = world.campaign(_planned(world, labels, recorded, name="release"))
    _retype(monkeypatch, {"metric": "other_score", "model_inputs": ["chosen"]})
    world.tick_all(campaign["id"])
    assert world.status(campaign["id"]) == "failed", dump(world, campaign["id"])
    (final,) = _final_attempts(world, campaign["id"])
    assert final["failure_class"] == "sealed_partition"
    assert final["failure_detail"].startswith("holdout_statistic_not_planned:")
    assert final["release_id"] is None
    assert _claims(world) == []


def _open_final(world, spec: dict, campaign_id: str = "campaign_direct"):
    """``open_claim`` for the final stage inside a rolled-back transaction, with no upstream
    stage to wait for (the ``chosen`` input dropped): only the claim transaction's plan check
    is under test."""
    import dataclasses

    from tessera_control import campaign_holdout

    normal = normalize(parse_spec(spec))
    stage = normal.stage("final")
    stage = dataclasses.replace(
        stage, inputs=tuple(item for item in stage.inputs if item.kind != "stage")
    )
    campaign = {
        "id": campaign_id,
        "org_id": "org_local",
        "project_id": world.env.project["id"],
        "spec_digest": "e" * 64,
    }
    connection = _connect(world.env.state / "tessera.sqlite3")
    try:
        connection.execute("BEGIN IMMEDIATE")
        try:
            return campaign_holdout.open_claim(
                connection,
                campaign,
                {"id": "approval_x"},
                stage,
                "2026-01-02T00:00:00Z",
                spec=normal,
            )
        finally:
            connection.rollback()
    finally:
        connection.close()


def test_open_claim_refuses_a_retyped_plan_inside_the_transaction(tmp_path, monkeypatch):
    """P3-9: the claim transaction's own ``plan_claim_problem`` (not the release recheck that
    runs before it) refuses with the code."""
    from tessera_control.campaign_holdout import PlanSealRefused

    world, labels, recorded, _ = _stat_world(tmp_path, statistic=None)
    spec = _planned(world, labels, recorded)
    _retype(monkeypatch, {"metric": "other_score", "model_inputs": ["chosen"]})
    with pytest.raises(PlanSealRefused) as raised:
        _open_final(world, spec)
    assert raised.value.code == "holdout_statistic_not_planned"
    assert _claims(world) == []


def _opened_typed_claim(world, campaign_id: str = "campaign_backstop") -> None:
    statistic = {
        "metric": "test_score",
        "value": None,
        "experiment_id": "rexp_x",
        "plan_digest": "0" * 64,
        "model_inputs": [{"name": "chosen", "digest": "a" * 64}],
    }
    connection = _connect(world.env.state / "tessera.sqlite3")
    try:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute(
            """INSERT INTO campaign_holdout_claims (id, org_id, project_id, partition_digest,
            claim_scope, campaign_id, stage_key, input_name, approval_id, spec_digest, status,
            opened_at, statistic_json) VALUES (?,?,?,?,?,?,?,?,?,?,'opened',?,?)""",
            (
                "holdout_claim_" + campaign_id,
                "org_local",
                world.env.project["id"],
                "b" * 64,
                PLANNED_SCOPE,
                campaign_id,
                "final",
                "labels",
                "approval_" + campaign_id,
                "d" * 64,
                "2026-01-01T00:00:00Z",
                json.dumps(statistic, sort_keys=True),
            ),
        )
        connection.commit()
    finally:
        connection.close()


@pytest.mark.parametrize(
    "measurements",
    [
        "[]",
        '[{"name": "test_score", "value": null}]',
        '[{"name": "test_score", "value": NaN}]',
        '[{"name": "test_score", "value": Infinity}]',
        '[{"name": "test_score", "value": "3.0"}]',
        '[{"name": "test_score", "value": true}]',
    ],
)
def test_a_typed_claim_never_closes_scored_without_a_finite_value(tmp_path, measurements):
    """P1-1 backstop: ``score_claim`` closes a typed claim ``spent`` (reason
    ``statistic_not_finite``, no scored values) rather than ``scored`` with a null or
    non-finite ``value``."""
    from tessera_control.campaign_holdout import score_claim

    world = _world(tmp_path)
    _opened_typed_claim(world)
    connection = _connect(world.env.state / "tessera.sqlite3")
    try:
        attempt = {"attempt": 1, "measurements_json": measurements}
        score_claim(connection, "campaign_backstop", "final", attempt, "2026-01-02T00:00:00Z")
        connection.commit()
    finally:
        connection.close()
    (row,) = _claims(world)
    assert (row["status"], row["close_reason"]) == ("spent", "statistic_not_finite")
    assert row["metrics_json"] is None and row["scored_attempt"] is None
    assert json.loads(row["statistic_json"])["value"] is None


def test_a_typed_claim_closes_scored_with_its_finite_value(tmp_path):
    from tessera_control.campaign_holdout import score_claim

    world = _world(tmp_path)
    _opened_typed_claim(world)
    connection = _connect(world.env.state / "tessera.sqlite3")
    try:
        attempt = {"attempt": 2, "measurements_json": '[{"name": "test_score", "value": 2}]'}
        score_claim(connection, "campaign_backstop", "final", attempt, "2026-01-02T00:00:00Z")
        connection.commit()
    finally:
        connection.close()
    (row,) = _claims(world)
    assert (row["status"], row["scored_attempt"]) == ("scored", 2)
    assert json.loads(row["statistic_json"])["value"] == 2


# -- the typed record ---------------------------------------------------------------------


def _api(world):
    from fastapi.testclient import TestClient

    from tessera_control.api import create_app

    client = TestClient(create_app(world.env.state), raise_server_exceptions=False)
    name, value = (world.env.state / "owner.header").read_text().strip().split(": ", 1)
    return client, {name: value}


def test_scored_claim_records_typed_statistic_and_plan_digest(tmp_path, monkeypatch):
    _bypass_admission(monkeypatch)
    world, labels, recorded, (experiment_id, plan_digest) = _stat_world(tmp_path)
    campaign = world.campaign(_planned(world, labels, recorded, name="typed"))
    world.tick_all(campaign["id"])
    assert world.status(campaign["id"]) == "succeeded", dump(world, campaign["id"])
    (row,) = _claims(world)
    select = world.row(
        """SELECT sha256 FROM campaign_stage_io WHERE campaign_id=? AND stage_key='select'
        AND direction='output'""",
        campaign["id"],
    )["sha256"]
    expected = {
        "metric": "test_score",
        "value": 3.0,
        "experiment_id": experiment_id,
        "plan_digest": plan_digest,
        "model_inputs": [{"name": "chosen", "digest": select}],
    }
    assert json.loads(row["statistic_json"]) == expected
    assert json.loads(row["metrics_json"]) == {"test_score": 3.0}

    receipt = json.loads(
        world.row("SELECT receipt_json FROM campaign_receipts WHERE campaign_id=?", campaign["id"])[
            "receipt_json"
        ]
    )
    assert receipt["holdout_claims"][0]["statistic"] == expected
    client, owner = _api(world)
    view = client.get(f"/campaigns/{campaign['id']}/holdout", headers=owner)
    assert view.status_code == 200, view.text
    assert view.json()["evaluation_stages"][0]["claim"]["statistic"] == expected
    listed = client.get(f"/projects/{world.env.project['id']}/holdout-claims", headers=owner)
    assert listed.status_code == 200, listed.text
    assert listed.json()["claims"][0]["statistic"] == expected


def test_both_codes_are_release_reason_codes():
    from tessera_control import campaign_holdout

    assert campaign_holdout.HOLDOUT_STATISTIC_NOT_PLANNED in campaign_holdout._REASON_CODES
    assert campaign_holdout.HOLDOUT_INPUTS_NOT_PLANNED in campaign_holdout._REASON_CODES


def test_claim_without_plan_statistic_has_no_statistic_key(tmp_path, monkeypatch):
    _bypass_admission(monkeypatch)
    world, labels, recorded, _ = _stat_world(tmp_path, statistic=None)
    campaign = world.campaign(_planned(world, labels, recorded, name="plain"))
    world.tick_all(campaign["id"])
    assert world.status(campaign["id"]) == "succeeded", dump(world, campaign["id"])
    (row,) = _claims(world)
    assert row["statistic_json"] is None
    receipt = json.loads(
        world.row("SELECT receipt_json FROM campaign_receipts WHERE campaign_id=?", campaign["id"])[
            "receipt_json"
        ]
    )
    assert "statistic" not in receipt["holdout_claims"][0]
    client, owner = _api(world)
    view = client.get(f"/campaigns/{campaign['id']}/holdout", headers=owner).json()
    assert "statistic" not in view["evaluation_stages"][0]["claim"]


# -- no re-scoring of holdout output --------------------------------------------------------

PERIODS = [
    {"period": "d1", "gross_return": 0.02, "turnover": 0.2},
    {"period": "d2", "gross_return": 0.015, "turnover": 0.1},
    {"period": "d3", "gross_return": 0.01, "turnover": 0.1},
    {"period": "d4", "gross_return": 0.012, "turnover": 0.05},
]


def _holdout_output(world, campaign_id: str) -> None:
    """Record ``PERIODS`` as an output of the campaign's holdout stage (only the lookup is
    under test)."""
    from tessera_control.score_terms import periods_digest

    world.env.execute(
        """INSERT INTO campaign_stage_io (id, org_id, project_id, campaign_id, stage_key,
        direction, name, kind, sha256, size_bytes, data_class, created_at)
        VALUES ('io_holdout_returns','org_local',?,?,'final','output','returns','other',?,10,
        'private_derived','2026-01-01T00:00:00Z')""",
        world.env.project["id"],
        campaign_id,
        periods_digest(PERIODS),
    )


def _score(world, path: str, body: dict, key: str):
    client, owner = _api(world)
    from tessera_control.approval_trust import DESKTOP_OWNER_LABEL

    headers = owner | {"X-Tessera-Automation": DESKTOP_OWNER_LABEL, "Idempotency-Key": key}
    return client.post(path, headers=headers, json=body)


def _program(world) -> str:
    response = _score(world, "/attempt-programs", {"name": "holdout"}, "program")
    assert response.status_code in (200, 201), response.text
    return response.json()["id"]


def _sealed_holdout_campaign(tmp_path, *, sealed: bool = True):
    """A campaign whose holdout stage reads ``labels``, approved before any plan; then (when
    ``sealed``) a plan pinning ``labels`` is locked, so the stage is a plan-sealed holdout."""
    from synthetic_module_fixture import synthetic
    from test_campaign_holdout import _lock_plan_pinning

    from tessera_control.research_modules import register_module

    world = _world(tmp_path)
    labels = _labels(world)
    campaign = world.campaign(_spec(world.env, labels, name="scored-holdout"))
    register_module(synthetic())
    if sealed:
        _lock_plan_pinning(world, *labels)
    _holdout_output(world, campaign["id"])
    return world, campaign


@pytest.mark.parametrize("with_campaign", [True, False])
def test_diagnostic_over_holdout_output_is_refused(tmp_path, with_campaign):
    world, campaign = _sealed_holdout_campaign(tmp_path)
    program = _program(world)
    body = {"periods": PERIODS, "role": "diagnostic", "bps_per_turn": 5.0, "n_resamples": 40}
    if with_campaign:
        body["campaign_id"] = campaign["id"]
    for path, key in (
        (f"/attempt-programs/{program}/scores/compute", "compute"),
        (f"/attempt-programs/{program}/scores", "record"),
    ):
        response = _score(world, path, body, f"{key}-{with_campaign}")
        assert response.status_code == 409, response.text
        assert response.json()["code"] == "score_source_is_holdout"
        # The matching campaign is named only when it is the request's campaign_id.
        detail = response.json()["detail"]
        assert (campaign["id"] in detail) is with_campaign, detail
        assert ("not described" in detail) is not with_campaign, detail
    assert world.env.query("SELECT * FROM research_attempt_program_scores") == []


def test_a_stored_spec_that_no_longer_parses_refuses_the_score(tmp_path):
    """P3-2: fail closed, as ``_route_sealed``: whether the stage is a holdout is unknown."""
    from tessera_control.campaign_holdout import plan_sealed_holdout_output
    from tessera_control.score_terms import periods_digest

    world, campaign = _sealed_holdout_campaign(tmp_path, sealed=False)
    connection = _connect(world.env.state / "tessera.sqlite3")
    try:
        assert plan_sealed_holdout_output(connection, "org_local", periods_digest(PERIODS)) is None
    finally:
        connection.close()
    world.env.execute(
        "UPDATE campaigns SET spec_json=? WHERE id=?", '{"version": 2}', campaign["id"]
    )
    program = _program(world)
    body = {"periods": PERIODS, "role": "diagnostic", "bps_per_turn": 5.0, "n_resamples": 40}
    response = _score(world, f"/attempt-programs/{program}/scores/compute", body, "unparsed")
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "score_source_is_holdout"
    assert "cannot be read" in response.json()["detail"]
    assert campaign["id"] not in response.json()["detail"]


def test_gate_score_over_holdout_output_is_refused(tmp_path):
    world, campaign = _sealed_holdout_campaign(tmp_path)
    program = _program(world)
    body = {"periods": PERIODS, "campaign_id": campaign["id"]}
    for path, key in (
        (f"/attempt-programs/{program}/scores/compute", "compute"),
        (f"/attempt-programs/{program}/scores", "record"),
    ):
        response = _score(world, path, body, key)
        assert response.status_code == 409, response.text
        assert response.json()["code"] == "score_source_is_holdout"


def test_a_holdout_that_no_plan_seals_is_not_refused(tmp_path):
    world, campaign = _sealed_holdout_campaign(tmp_path, sealed=False)
    program = _program(world)
    diagnostic = {"periods": PERIODS, "role": "diagnostic", "bps_per_turn": 5.0, "n_resamples": 40}
    response = _score(world, f"/attempt-programs/{program}/scores/compute", diagnostic, "d")
    assert response.status_code == 200, response.text
    gate = {"periods": PERIODS, "campaign_id": campaign["id"]}
    response = _score(world, f"/attempt-programs/{program}/scores/compute", gate, "g")
    # Refused for its own reasons (no verified gate binding), never as holdout output.
    assert response.json().get("code") != "score_source_is_holdout", response.text


def test_score_routes_document_the_refusal():
    from fastapi import FastAPI

    from tessera_control.attempt_ledger_api import router

    app = FastAPI()
    app.include_router(router)
    paths = app.openapi()["paths"]
    for path in (
        "/attempt-programs/{program_id}/scores/compute",
        "/attempt-programs/{program_id}/scores",
    ):
        text = paths[path]["post"]["responses"]["409"]["description"]
        assert "`score_source_is_holdout`" in text
    from tessera_mcp.client import SCORE_REFUSALS

    assert "score_source_is_holdout" in SCORE_REFUSALS


# -- schema 101 ---------------------------------------------------------------------------


def test_migration_100_to_101_adds_the_statistic_column(tmp_path):
    from tessera_control.migrations import (
        HOLDOUT_STATISTIC_SCHEMA_VERSION,
        LATEST_SCHEMA_VERSION,
        migrate_database,
    )
    from tessera_control.store import initialize_state

    # The gate-compute record (102, ADR 0344) and the holdout lifecycle (103) follow; the
    # chain runs to the end.
    assert HOLDOUT_STATISTIC_SCHEMA_VERSION == 101 and LATEST_SCHEMA_VERSION == 103
    fresh, upgraded = tmp_path / "fresh", tmp_path / "upgraded"
    initialize_state(fresh)
    initialize_state(upgraded)
    path = upgraded / "tessera.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE campaign_holdout_claims DROP COLUMN statistic_json")
        db.execute("UPDATE schema_meta SET schema_version=100")
    assert migrate_database(path, _connect) == LATEST_SCHEMA_VERSION

    def columns(state):
        with sqlite3.connect(state / "tessera.sqlite3") as db:
            rows = db.execute("PRAGMA table_info(campaign_holdout_claims)").fetchall()
        # Order aside: ALTER adds the column last, after the schema 103 ones this table keeps.
        return sorted(row[1:3] for row in rows)

    assert columns(upgraded) == columns(fresh)
    assert ("statistic_json", "TEXT") in columns(fresh)
    # Idempotent: the migration re-runs without change.
    from tessera_control.migrations import migrate_holdout_statistic_schema

    with sqlite3.connect(path) as db:
        migrate_holdout_statistic_schema(db)
    assert columns(upgraded) == columns(fresh)
