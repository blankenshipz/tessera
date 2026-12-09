"""Campaign preflight (ADR 0276): derivation, binding, the admission gate and the CLI read."""

from __future__ import annotations

import json
import sqlite3

import pytest
from campaign_fixture import IMAGE, Env
from pydantic import ValidationError

from tessera_control import campaign_providers as cp
from tessera_control import cli
from tessera_control.campaign_models import parse_spec_json, spec_digest
from tessera_control.campaign_preflight import (
    PREFLIGHT_NOT_PASSED,
    PREFLIGHT_READS_HOLDOUT,
    PreflightError,
    admission_refusal,
    binding_digest,
    derive_preflight,
)
from tessera_control.campaign_provider_worker import register_from_config
from tessera_control.campaign_store import CampaignStore
from tessera_control.store import Conflict, canonical_digest

LABELS = "b" * 64
OTHER_IMAGE = "python@sha256:" + "c" * 64


@pytest.fixture(autouse=True)
def _restore_local_docker():
    yield
    register_from_config(None)


def _snapshot(name, digest, snapshot_id=None):
    return {
        "kind": "snapshot",
        "name": name,
        "snapshot_id": snapshot_id or f"snap-{name}",
        "digest": digest,
        "data_class": "public",
    }


def _from(name, stage, *outputs):
    return {"kind": "stage", "name": name, "stage": stage, "outputs": list(outputs)}


def _stage(key, inputs, argv=("python", "-m", "job"), image=IMAGE, outputs=("result",), **extra):
    return {
        "key": key,
        "provider": "local-docker",
        "runtime": "docker-cpu-v1",
        "image": image,
        "argv": list(argv),
        "outputs": [
            {"name": n, "path": f"{n}.json", "kind": "other", "max_bytes": 1024} for n in outputs
        ],
        "max_duration_seconds": 600,
        "max_exposure_cents": 100,
        "inputs": inputs,
        **extra,
    }


def _spec(*stages, **extra):
    return {
        "version": 2,
        "name": "a study",
        "budget_cap_cents": 500,
        "deadline_seconds": 7200,
        "stages": list(stages),
        **extra,
    }


def _parse(spec):
    return parse_spec_json(json.dumps(spec))


DATA = _snapshot("data", "d" * 64)


def _pipeline(**extra):
    prep = _stage("prep", [DATA], argv=("python", "-m", "prep"))
    seeds = [
        _stage(
            f"train{seed}",
            [_from("feats", "prep", "result")],
            argv=("python", "-m", "train", f"--seed={seed}"),
            stop_when=[{"metric": "loss", "op": "le", "value": 0.1}],
            metrics=[{"name": "loss", "path": "result.json", "json_pointer": "/loss"}],
            expected_duration_seconds=300,
        )
        for seed in (1, 2, 3)
    ]
    return _spec(prep, *seeds, **extra)


# -- derivation ---------------------------------------------------------------------------


def test_each_stage_type_runs_once_with_the_preflight_argv_and_bound():
    spec = _parse(_pipeline(preflight={}))
    derived = derive_preflight(spec)
    keys = [stage.key for stage in derived.spec.stages]
    assert keys == ["prep", "train1"]
    assert derived.covers == {"prep": ["prep"], "train1": ["train1", "train2", "train3"]}
    train = derived.spec.stages[1]
    assert train.argv == ["python", "-m", "train", "--seed=1", "--preflight"]
    assert train.max_duration_seconds == 120
    assert train.stop_when == [] and train.expected_duration_seconds is None
    assert [m.name for m in train.metrics] == ["loss"]  # the declared shape is kept
    assert train.image == IMAGE and train.inputs[0].stage == "prep"
    assert derived.spec.budget_cap_cents == 50
    assert all(stage.max_exposure_cents <= 50 for stage in derived.spec.stages)
    mark = derived.spec.preflight_of
    assert mark.source_spec_digest == spec_digest(spec) and mark.seconds == 120
    assert derived.spec.preflight is None
    assert derived.spec.name == "preflight: a study"


def test_another_entrypoint_in_the_same_image_is_its_own_type():
    one = _stage("one", [DATA], argv=("python", "-m", "prep"))
    two = _stage("two", [DATA], argv=("python", "-m", "train"))
    three = _stage("three", [DATA], argv=("python", "-m", "train"), env={"STEPS": "20"})
    four = _stage("four", [DATA], argv=("python", "-m", "train"), env={"STEPS": "50"})
    derived = derive_preflight(_parse(_spec(one, two, three, four, preflight={})))
    groups = sorted(sorted(keys) for keys in derived.covers.values())
    assert groups == [["four", "three"], ["one"], ["two"]]


def test_derivation_is_deterministic_and_the_options_apply():
    spec = _parse(
        _pipeline(
            preflight={
                "seconds": 90,
                "budget_cap_cents": 20,
                "append_argv": ["--smoke", "--steps=2"],
                "split_by_argv": True,
            }
        )
    )
    first, second = derive_preflight(spec), derive_preflight(spec)
    assert spec_digest(first.spec) == spec_digest(second.spec)
    assert [s.key for s in first.spec.stages] == ["prep", "train1", "train2", "train3"]
    assert first.spec.stages[2].argv[-2:] == ["--smoke", "--steps=2"]
    assert first.spec.stages[2].max_duration_seconds == 90
    assert first.spec.budget_cap_cents == 20


def test_a_different_image_is_a_different_type_and_upstream_inputs_follow_the_representative():
    prep_a = _stage("prepa", [DATA], argv=("python", "-m", "job", "--part=1"))
    prep_b = _stage("prepb", [DATA], argv=("python", "-m", "job", "--part=2"))  # same type
    fit = _stage("fit", [_from("x", "prepb", "result")], image=OTHER_IMAGE)
    derived = derive_preflight(_parse(_spec(prep_a, prep_b, fit, preflight={})))
    assert [s.key for s in derived.spec.stages] == ["prepa", "fit"]
    assert derived.spec.stages[1].inputs[0].stage == "prepa"


def test_sealed_stages_are_never_preflighted():
    fit = _stage("fit", [DATA])
    score = _stage(
        "score",
        [_from("model", "fit", "result"), _snapshot("labels", LABELS)],
        image=OTHER_IMAGE,
        roles=["evaluation"],
    )
    report = _stage(
        "report", [_from("s", "score", "result")], argv=("python", "-m", "r"), roles=["evaluation"]
    )
    spec = _parse(
        _spec(
            fit,
            score,
            report,
            preflight={},
            seals=[{"name": "heldout", "role": "evaluation", "digest": LABELS}],
        )
    )
    derived = derive_preflight(spec)
    assert [s.key for s in derived.spec.stages] == ["fit"]
    assert derived.excluded == {"score": "sealed", "report": "sealed"}
    assert derived.spec.seals is None
    assert LABELS not in json.dumps(derived.spec.model_dump(mode="json"))
    assert [e.model_dump() for e in derived.spec.preflight_of.excluded] == [
        {"stage": "score", "reason": "sealed"},
        {"stage": "report", "reason": "sealed"},
    ]


def test_scored_stages_and_their_dependants_are_never_preflighted():
    fit = _stage("fit", [DATA])
    score = _stage(
        "score",
        [_from("model", "fit", "result")],
        image=OTHER_IMAGE,
        evaluation={},
        metrics=[{"name": "acc", "path": "result.json", "json_pointer": "/acc"}],
    )
    report = _stage("report", [_from("s", "score", "result")], argv=("python", "-m", "r"))
    derived = derive_preflight(_parse(_spec(fit, score, report, preflight={})))
    assert [s.key for s in derived.spec.stages] == ["fit"]
    assert derived.excluded == {"score": "evaluation", "report": "upstream_excluded"}


def test_a_spec_with_nothing_to_preflight_is_refused_when_parsed():
    score = _stage("score", [_snapshot("labels", LABELS)], roles=["evaluation"])
    spec = _spec(score, seals=[{"name": "h", "role": "evaluation", "digest": LABELS}])
    _parse(spec)  # without preflight the spec is fine
    with pytest.raises(ValidationError, match="No stage"):
        _parse({**spec, "preflight": {}})
    with pytest.raises(PreflightError, match="No stage"):
        derive_preflight(_parse(spec))


def test_submit_lineage_records_are_dropped_but_the_pins_stay():
    pinned = {
        "kind": "artifact",
        "name": "model",
        "campaign_id": "campaign_earlier",
        "stage": "fit",
        "output": "result",
        "sha256": "e" * 64,
        "resolved_from": {"predecessor": "earlier", "source_receipt_sha256": "f" * 64},
    }
    derived = derive_preflight(_parse(_spec(_stage("use", [pinned]), preflight={})))
    dumped = derived.spec.model_dump(mode="json")["stages"][0]["inputs"][0]
    assert "resolved_from" not in dumped and dumped["sha256"] == "e" * 64


def test_a_preflight_spec_cannot_be_scored_or_sealed_or_ask_for_its_own_preflight():
    derived = derive_preflight(_parse(_pipeline(preflight={}))).spec.model_dump(mode="json")
    for change in (
        {"seals": [{"name": "h", "role": "evaluation", "digest": LABELS}]},
        {"preflight": {}},
    ):
        with pytest.raises(ValidationError):
            _parse({**derived, **change})
    stages = [dict(stage) for stage in derived["stages"]]
    stages[0]["roles"] = ["evaluation"]
    with pytest.raises(ValidationError, match="never scored"):
        _parse({**derived, "stages": stages})
    with pytest.raises(PreflightError):
        derive_preflight(_parse(derived))


def test_the_preflight_cap_cannot_exceed_the_campaign_cap():
    with pytest.raises(ValidationError, match="preflight.budget_cap_cents"):
        _parse(_pipeline(preflight={"budget_cap_cents": 600}))


def test_absent_preflight_keeps_the_spec_digest():
    plain = _pipeline()
    assert "preflight" not in _parse(plain).model_dump(mode="json")
    assert spec_digest(_parse(plain)) == canonical_digest(_parse(plain).model_dump(mode="json"))


def test_binding_folds_only_submit_computed_parts():
    base = _stage("fit", [DATA])
    request = {
        "provider": "salad",
        "runtime": "salad-workload-v1",
        "provider_config": {"adapt": {"profile": "cpu-small"}},
    }
    expanded = {
        **request,
        "provider_config": {"profile": "cpu-small", "adapted": True, "workload": {"x": 1}},
        "max_exposure_cents": 3,
    }
    as_request = _spec({**base, "alternate_providers": [request]})
    as_expanded = _spec({**base, "alternate_providers": [expanded]})
    from tessera_control.campaign_models import CampaignSpecV2

    def model(value):  # unvalidated: the expanded config is the provider's business
        return CampaignSpecV2.model_construct(
            **{**value, "stages": [_construct_stage(s) for s in value["stages"]]}
        )

    assert binding_digest(model(as_request)) == binding_digest(model(as_expanded))
    other_profile = json.loads(json.dumps(as_expanded))
    other_profile["stages"][0]["alternate_providers"][0]["provider_config"]["profile"] = "gpu"
    assert binding_digest(model(other_profile)) != binding_digest(model(as_request))
    other_argv = json.loads(json.dumps(as_request))
    other_argv["stages"][0]["argv"] = ["python", "-c", "pass"]
    assert binding_digest(model(other_argv)) != binding_digest(model(as_request))


def _construct_stage(stage):
    from tessera_control.campaign_models import ProviderCandidate, StageV2

    listed = stage.get("alternate_providers") or []
    alternates = [ProviderCandidate.model_construct(**item) for item in listed]
    data = _parse(_spec({k: v for k, v in stage.items() if k != "alternate_providers"}))
    fields = {k: getattr(data.stages[0], k) for k in StageV2.model_fields}
    fields["alternate_providers"] = alternates or None
    return StageV2.model_construct(**fields)


# -- admission gate -----------------------------------------------------------------------


def _local_env(tmp_path):
    env = Env(tmp_path)
    cp.configure_providers({"local_docker": {"worker_principal_id": env.worker["id"]}})
    return env


def _real_spec(env, **preflight):
    data = _snapshot("code", env.snapshot_digest, env.snapshot_id)
    prep = _stage("prep", [data], argv=("python", "-m", "prep"))
    fit = _stage(
        "fit",
        [data, _from("feats", "prep", "result")],
        argv=("python", "-m", "fit", "--seed=1"),
        image=OTHER_IMAGE,
    )
    fit2 = {**fit, "key": "fit2", "argv": ["python", "-m", "fit", "--seed=2"]}
    return _spec(prep, fit, fit2, preflight=preflight)


def _approve(env, campaign):
    body = {
        "expected_revision": campaign["revision"],
        "expected_spec_digest": campaign["spec_digest"],
    }
    env.counter += 1
    return env.store.approve_campaign(
        env.human(), campaign["id"], f"approve-{env.counter}", canonical_digest(body), body
    )  # fmt: skip


def _finish(env, campaign_id, status="succeeded"):
    env.execute("UPDATE campaigns SET status=? WHERE id=?", status, campaign_id)
    env.execute("UPDATE campaign_stages SET status=? WHERE campaign_id=?", status, campaign_id)


def test_a_campaign_asking_for_preflight_is_admitted_only_after_its_preflight_passed(tmp_path):
    env = _local_env(tmp_path)
    real = env.submit(spec=_real_spec(env))
    with pytest.raises(Conflict, match=PREFLIGHT_NOT_PASSED):
        _approve(env, real)
    assert env.query("SELECT status FROM campaigns WHERE id=?", real["id"])[0][0] == "submitted"

    view = CampaignStore(env.state).get_campaign_preflight(env.owner, real["id"])
    assert view["required"] is True and view["passed_by"] is None
    assert view["covers"] == {"prep": ["prep"], "fit": ["fit", "fit2"]}
    assert view["source_spec_digest"] == real["spec_digest"]
    pre = env.submit(spec=view["spec"])
    assert pre["budget_cap_cents"] == 50

    # Running is not passing; a failed preflight never passes either.
    status, approved = _approve(env, pre)
    assert status == 200 and approved["status"] == "running"
    with pytest.raises(Conflict, match=PREFLIGHT_NOT_PASSED):
        _approve(env, real)
    _finish(env, pre["id"], "failed")
    with pytest.raises(Conflict, match=PREFLIGHT_NOT_PASSED):
        _approve(env, real)
    # A succeeded campaign with a stage that did not succeed does not pass.
    env.execute("UPDATE campaigns SET status='succeeded' WHERE id=?", pre["id"])
    with pytest.raises(Conflict, match=PREFLIGHT_NOT_PASSED):
        _approve(env, real)

    _finish(env, pre["id"])
    view = CampaignStore(env.state).get_campaign_preflight(env.owner, real["id"])
    assert view["passed_by"] == pre["id"]
    status, approved = _approve(env, real)
    assert status == 200 and approved["status"] == "running"


def test_a_preflight_that_ran_something_else_does_not_pass(tmp_path):
    env = _local_env(tmp_path)
    real = env.submit(spec=_real_spec(env))
    view = CampaignStore(env.state).get_campaign_preflight(env.owner, real["id"])
    for change in ("argv", "image", "other_project_digest"):
        forged = json.loads(json.dumps(view["spec"]))
        if change == "argv":
            forged["stages"][1]["argv"] = ["python", "-c", "pass"]
        elif change == "image":
            forged["stages"][1]["image"] = IMAGE
        else:
            forged["name"] = "preflight: renamed"
        pre = env.submit(spec=forged)
        _finish(env, pre["id"])
    with pytest.raises(Conflict, match=PREFLIGHT_NOT_PASSED):
        _approve(env, real)


def test_a_preflight_for_another_spec_digest_does_not_pass(tmp_path):
    env = _local_env(tmp_path)
    first = env.submit(spec=_real_spec(env))
    view = CampaignStore(env.state).get_campaign_preflight(env.owner, first["id"])
    _finish(env, env.submit(spec=view["spec"])["id"])
    assert _approve(env, first)[0] == 200
    changed = env.submit(spec=_real_spec(env, seconds=90))
    with pytest.raises(Conflict, match=PREFLIGHT_NOT_PASSED):
        _approve(env, changed)


def test_a_campaign_without_preflight_is_admitted_as_before(tmp_path):
    env = _local_env(tmp_path)
    spec = _real_spec(env)
    del spec["preflight"]
    status, approved = _approve(env, env.submit(spec=spec))
    assert status == 200 and approved["status"] == "running"


def test_preflight_outputs_cannot_feed_another_campaign(tmp_path):
    env = _local_env(tmp_path)
    real = env.submit(spec=_real_spec(env))
    view = CampaignStore(env.state).get_campaign_preflight(env.owner, real["id"])
    pre = env.submit(spec=view["spec"])
    connection = sqlite3.connect(env.state / "tessera.sqlite3")
    connection.row_factory = sqlite3.Row
    try:
        live = {"org_id": env.owner["org_id"]}
        spec = _parse(_real_spec(env))
        with pytest.raises(Conflict, match="preflight campaign"):
            CampaignStore._resolve_receipt_refs(
                connection, live, env.project["id"], spec, {"earlier": pre["id"]}
            )
    finally:
        connection.close()


def test_an_artifact_input_from_a_preflight_campaign_is_refused(tmp_path):
    env = _local_env(tmp_path)
    real = env.submit(spec=_real_spec(env))
    view = CampaignStore(env.state).get_campaign_preflight(env.owner, real["id"])
    pre = env.submit(spec=view["spec"])
    pinned = {
        "kind": "artifact",
        "name": "model",
        "campaign_id": pre["id"],
        "stage": "prep",
        "output": "result",
        "sha256": "e" * 64,
    }
    spec = _parse(_spec(_stage("use", [pinned])))
    connection = sqlite3.connect(env.state / "tessera.sqlite3")
    connection.row_factory = sqlite3.Row
    try:
        campaign = {"org_id": env.owner["org_id"], "project_id": env.project["id"]}
        refusal = admission_refusal(connection, {**campaign, "spec_digest": "0" * 64}, spec)
        assert refusal.startswith("preflight_output_input")
        other = {**pinned, "campaign_id": real["id"]}
        assert (
            admission_refusal(connection, campaign, _parse(_spec(_stage("use", [other])))) is None
        )
    finally:
        connection.close()
    with pytest.raises(Conflict, match="preflight campaign"):
        env.submit(spec=_spec(_stage("use", [pinned])))


def test_a_preflight_never_mounts_a_claimed_holdout_partition():
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute(
        "CREATE TABLE campaign_holdout_claims (project_id TEXT, partition_digest TEXT)"
    )
    derived = derive_preflight(_parse(_pipeline(preflight={}))).spec
    campaign = {"project_id": "p1", "org_id": "o1", "spec_digest": "0" * 64}
    assert admission_refusal(connection, campaign, derived) is None
    connection.execute("INSERT INTO campaign_holdout_claims VALUES ('p1', ?)", ("d" * 64,))
    assert admission_refusal(connection, campaign, derived).startswith(PREFLIGHT_READS_HOLDOUT)
    plain = _parse(_pipeline())
    assert admission_refusal(connection, campaign, plain) is None


# -- CLI ----------------------------------------------------------------------------------


class FakeTransport:
    calls: list[tuple] = []

    def __init__(self, origin, authorization):
        pass

    def __call__(self, method, path, body=None, key=None):
        FakeTransport.calls.append((method, path))
        return 200, {"campaign_id": "c1", "required": True, "passed_by": None, "spec": {"v": 2}}


def test_cli_preflight_spec_reads_and_writes_the_derived_spec(tmp_path, capsys):
    header = tmp_path / "owner.header"
    header.write_text("Authorization: Bearer synthetic-owner\n")
    header.chmod(0o600)
    out = tmp_path / "preflight.json"
    arguments = cli.parser().parse_args(
        ["campaign", "preflight-spec", "--campaign-id", "c1", "--owner-header", str(header),
         "--out", str(out)]
    )  # fmt: skip
    assert cli.run_campaign(arguments, FakeTransport) == 0
    assert FakeTransport.calls == [("GET", "/campaigns/c1/preflight")]
    assert json.loads(out.read_text()) == {"v": 2}
    printed = json.loads(capsys.readouterr().out)
    assert "spec" not in printed and printed["spec_written_to"] == str(out)
