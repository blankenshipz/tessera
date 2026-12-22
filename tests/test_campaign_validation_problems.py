"""Coded campaign validation: every problem at once, one shared validate/submit check, detailed
422 bodies that repeat no submitted value, and the default move bound of listed alternates."""

from __future__ import annotations

import copy
import json
import logging

import pytest
from campaign_fixture import IMAGE, Env
from fastapi.testclient import TestClient
from salad_campaign_fixture import (  # noqa: F401
    SaladWorld,
    salad_provider_reset,
    salad_spec,
    salad_stage,
)
from test_salad_alternate_profiles_spec import _alt, _multi

from tessera_control import campaign_models as models
from tessera_control import campaign_problems
from tessera_control.api import create_app
from tessera_control.campaign_problems import (
    MAX_REQUEST_PROBLEMS,
    Problem,
    Refusals,
    SpecProblems,
    is_campaign_path,
    request_error_body,
    request_problems,
)
from tessera_control.campaign_rerun import RERUN_EVENT
from tessera_control.campaign_salad_retry_default import (
    author_spec_json,
    request_payload,
    with_salad_infra_retry_default,
)
from tessera_control.store import Conflict, NotFound, StoreError, canonical_digest

DEST = {"X-Agent-Destination": "planner.local"}
SUBMIT = ["campaign:submit", "campaign:read"]
SECRET = "hunter2-do-not-repeat-me"
OLD_422 = {"detail": "Invalid request."}


@pytest.fixture
def world(tmp_path):
    env = Env(tmp_path)
    env.agent(SUBMIT, "planner")
    return env, TestClient(create_app(env.state))


def _spec(env):
    """The fixture's spec with no object shared between its stages."""
    return json.loads(json.dumps(env.spec()))


def _post(client, path, body, key="k1"):
    headers = {"Authorization": "Bearer synthetic-planner-token-" + "x" * 30, **DEST}
    return client.post(path, json=body, headers={**headers, "Idempotency-Key": key})


def _validate(env, client, spec, **body):
    return _post(
        client, f"/projects/{env.project['id']}/campaign-specs/validate", {"spec": spec, **body}
    )


def _submit(env, client, spec, key="k1", **body):
    return _post(client, f"/projects/{env.project['id']}/campaigns", {"spec": spec, **body}, key)


def _found(response):
    return [(item["code"], item["path"]) for item in response.json()["problems"]]


def _count(env):
    return env.query("SELECT count(*) FROM campaigns")[0][0]


# -- T2: three defects, three coded problems, then submit succeeds ----------


def test_three_structural_defects_come_back_together_and_the_fixed_spec_submits(world):
    env, client = world
    spec = _spec(env)
    spec["stages"][0]["metrics"][0]["path"] = "missing.json"
    spec["stages"][0]["max_exposure_cents"] = 11  # over the 10-cent campaign cap
    spec["stages"][1]["inputs"][1]["stage"] = "nowhere"
    expected = [
        ("metric_path_not_output", "stages[0].metrics[0].path"),
        ("hold_over_campaign_cap", "stages[0].max_exposure_cents"),
        ("unknown_stage", "stages[1].inputs[1].stage"),
    ]
    refused = _validate(env, client, spec)
    assert refused.status_code == 422
    assert _found(refused) == expected
    assert refused.json()["problem_count"] == 3
    assert "problems_truncated" not in refused.json()
    assert all(item["message"] for item in refused.json()["problems"])
    # Submit answers the same thing, and the order never varies.
    assert _submit(env, client, spec).json() == refused.json()
    assert _validate(env, client, spec).json() == refused.json()
    assert _count(env) == 0

    spec["stages"][0]["metrics"][0]["path"] = "data.json"
    spec["stages"][0]["max_exposure_cents"] = 6
    spec["stages"][1]["inputs"][1]["stage"] = "s1"
    checked = _validate(env, client, spec)
    assert checked.status_code == 200 and checked.json()["valid"] is True
    submitted = _submit(env, client, spec, "k2")
    assert submitted.status_code == 201
    assert submitted.json()["spec_digest"] == checked.json()["spec_digest"]


def test_three_reference_defects_come_back_together_and_the_fixed_spec_submits(world):
    env, client = world
    good = _spec(env)
    spec = copy.deepcopy(good)
    spec["worker_principal_id"] = "nobody"
    spec["stages"][0]["inputs"][0]["snapshot_id"] = "snapshot_missing"
    spec["stages"][1]["inputs"][0]["digest"] = "f" * 64
    refused = _validate(env, client, spec)
    assert refused.status_code == 409
    codes = _found(refused)
    assert ("worker_refused", "worker_principal_id") in codes
    assert ("input_refused", "stages[0].inputs[0]") in codes
    assert ("input_refused", "stages[1].inputs[0]") in codes
    # An unresolved input is reported once, not again by each check that would read it.
    assert "input_not_admitted" not in {code for code, _ in codes}
    body = refused.json()
    # ``detail`` still leads with the text a one-problem refusal has.
    assert body["detail"].startswith(body["problems"][0]["message"])
    assert body["problem_count"] == len(body["problems"])
    assert _submit(env, client, spec).json() == body
    assert _count(env) == 0
    assert _submit(env, client, good, "k2").status_code == 201


def test_a_single_reference_problem_keeps_its_detail_and_type(world):
    env, client = world
    spec = _spec(env)
    spec["stages"][0]["inputs"][0]["digest"] = "f" * 64
    refused = _validate(env, client, spec)
    message = "Campaign input snapshot does not match its pinned digest."
    assert refused.status_code == 409 and refused.json() == {
        "detail": message,
        "problems": [{"code": "input_refused", "path": "stages[0].inputs[0]", "message": message}],
        "problem_count": 1,
    }


# -- structure ----------


def _v2_stage(key, inputs, **extra):
    return {
        "key": key,
        "provider": "local-docker",
        "runtime": "docker-cpu-v1",
        "image": IMAGE,
        "argv": ["python", "job.py"],
        "outputs": [{"name": "result", "path": "result.json", "kind": "other", "max_bytes": 64}],
        "max_duration_seconds": 60,
        "max_exposure_cents": 5,
        "inputs": inputs,
        **extra,
    }


def _v2(*stages, **extra):
    base = {"version": 2, "name": "x", "budget_cap_cents": 50, "deadline_seconds": 3600}
    return {**base, "stages": list(stages), **extra}


def _snapshot(name="data"):
    ref = {"snapshot_id": "snap", "digest": "a" * 64, "data_class": "public"}
    return {"kind": "snapshot", "name": name, **ref}


def _from(stage, *outputs):
    return {"kind": "stage", "name": "up", "stage": stage, "outputs": list(outputs)}


def _problems(spec):
    with pytest.raises(ValueError) as caught:
        models.parse_spec(spec)
    (error,) = caught.value.errors()
    return error["ctx"]["error"]


def test_v2_structure_collects_spec_wide_and_stage_problems_in_one_fixed_order():
    spec = _v2(
        _v2_stage("a", [_snapshot(), _snapshot()], code_input="ghost"),
        _v2_stage("b", [_from("a", "nope")]),
        _v2_stage("c", [_from("ghost", "result")]),
        _v2_stage("c", [_snapshot()], provider="not-registered"),
        config_digest="b" * 64,
        seals=[{"name": "s", "role": "evaluation", "stage": "ghost", "output": "result"}],
    )
    error = _problems(spec)
    assert isinstance(error, SpecProblems)
    assert [(p.code, p.path) for p in error.problems] == [
        ("config_without_module", "config_digest"),
        ("undeclared_output", "stages[1].inputs[0].outputs"),
        ("unknown_stage", "stages[2].inputs[0].stage"),
        ("duplicate_stage_key", "stages[3].key"),
        ("duplicate_input_name", "stages[0].inputs[1].name"),
        ("unknown_code_input", "stages[0].code_input"),
        ("unknown_stage", "seals[0].stage"),
        ("unknown_provider", "stages[3].provider"),
    ]
    assert [p for p in _problems(spec).problems] == list(error.problems)


def test_an_undeclared_output_that_equals_a_declared_path_is_still_refused():
    upstream = _v2_stage("a", [_snapshot()])
    upstream["outputs"][0]["path"] = "model"
    error = _problems(_v2(upstream, _v2_stage("b", [_from("a", "model")])))
    assert [p.code for p in error.problems] == ["undeclared_output"]


def test_a_cycle_is_one_problem_and_an_unknown_stage_is_not_also_a_cycle():
    cycle = _v2(_v2_stage("a", [_from("b", "result")]), _v2_stage("b", [_from("a", "result")]))
    assert [p.code for p in _problems(cycle).problems] == ["stage_cycle"]
    own = _v2(_v2_stage("a", [_from("a", "result")]), _v2_stage("b", [_from("ghost", "result")]))
    assert {p.code for p in _problems(own).problems} == {"self_input", "unknown_stage"}


def test_one_problem_reads_as_before_and_more_are_added_after_it():
    one = SpecProblems([Problem("a", "stages[0]", "First.")])
    assert str(one) == "First."
    two = SpecProblems([*one.problems, Problem("b", "stages[1]", "Second.")])
    assert str(two) == "First. (1 more problem: stages[1]: Second.)"


def test_v1_backend_field_rules_are_collected_without_a_second_report(world):
    env, _client = world
    spec = _spec(env)
    for stage in spec["stages"]:
        stage["env"] = {"A": "b"}
    assert [(p.code, p.path) for p in _problems(spec).problems] == [
        ("env_unsupported", "stages[0].env"),
        ("env_unsupported", "stages[1].env"),
    ]


# -- validate and submit are one check ----------


def _preflight_campaign(env):
    """A stored campaign marked as a preflight, whose output another spec may try to pin."""
    campaign = env.submit()
    (row,) = env.query("SELECT spec_json FROM campaigns WHERE id=?", campaign["id"])
    stored = {**json.loads(row["spec_json"]), "preflight_of": {"spec_digest": "a" * 64}}
    env.execute("UPDATE campaigns SET spec_json=? WHERE id=?", json.dumps(stored), campaign["id"])
    return campaign["id"]


def test_validate_refuses_an_input_from_a_preflight_campaign_as_submit_does(world):
    env, client = world
    ident = _preflight_campaign(env)
    pin = {
        "kind": "artifact",
        "name": "model",
        "campaign_id": ident,
        "stage": "s1",
        "output": "out0",
        "sha256": "e" * 64,
    }
    checked = _validate(env, client, _v2(_v2_stage("use", [pin])))
    submitted = _submit(env, client, _v2(_v2_stage("use", [pin])))
    assert checked.status_code == submitted.status_code == 409
    assert checked.json() == submitted.json()
    assert _found(checked)[0] == ("preflight_output_input", "stages[0].inputs[0]")
    assert "preflight outputs never feed another campaign" in checked.json()["detail"]


def test_both_routes_run_the_one_shared_function(world, monkeypatch):
    env, client = world
    calls = []
    store_type = type(client.app.state.campaigns)
    original = store_type._prepare_submission

    def counted(self, *args, **kwargs):
        calls.append(kwargs)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(store_type, "_prepare_submission", counted)
    assert _validate(env, client, env.spec()).status_code == 200
    assert _submit(env, client, env.spec()).status_code == 201
    assert calls == [{}, {"rerun": False}]

    def refuse(self, *args, **kwargs):
        raise Conflict("shared refusal")

    monkeypatch.setattr(store_type, "_prepare_submission", refuse)
    assert _validate(env, client, env.spec()).json() == {"detail": "shared refusal"}
    assert _submit(env, client, env.spec(), "k2").json() == {"detail": "shared refusal"}


def test_every_bad_reference_and_predecessor_is_named(world):
    env, client = world
    refs = [
        {
            "kind": "receipt_output",
            "name": f"r{index}",
            "campaign_id": f"campaign_missing{index}",
            "stage": "s1",
            "output": "out",
        }
        for index in range(2)
    ]
    checked = _validate(env, client, _v2(_v2_stage("use", refs)))
    assert checked.status_code == 409
    assert _found(checked) == [
        ("receipt_output_refused", "stages[0].inputs[0]"),
        ("receipt_output_refused", "stages[0].inputs[1]"),
    ]
    unused = _validate(
        env, client, _v2(_v2_stage("use", [_snapshot()])), predecessors={"one": "c1", "two": "c2"}
    )
    assert _found(unused) == [
        ("unused_predecessor", "predecessors.one"),
        ("unused_predecessor", "predecessors.two"),
    ]


def test_a_held_control_plane_refuses_submit_only(world):
    """Intentional: the dry run writes nothing, so a restore hold does not concern it."""
    env, client = world
    env.execute("UPDATE control_recovery SET state='held_restore' WHERE singleton=1")
    assert _validate(env, client, env.spec()).status_code == 200
    assert _submit(env, client, env.spec()).status_code == 403


# -- reference collection ----------


def _raise(error):
    raise error


def test_refusals_keep_the_first_type_and_never_hide_a_refusal_behind_a_crash(caplog):
    found = Refusals()
    assert found.run("a", "p", lambda: None) is True
    assert found.run("gone", "stages[0]", _raise, NotFound("Missing.")) is False
    with caplog.at_level(logging.WARNING, logger=campaign_problems.__name__):
        assert found.run("later", "stages[1]", _raise, KeyError("cascade")) is False
    assert "KeyError" in caplog.text and "cascade" not in caplog.text
    coded = Conflict("own: code")
    coded.code = "own"
    assert found.run("default", "stages[2]", _raise, coded) is False
    with pytest.raises(NotFound, match=r"^Missing\. \(1 more problem") as caught:
        found.raise_found()
    assert [p.code for p in caught.value.problems] == ["gone", "own"]


def test_refusals_let_storage_trouble_and_a_first_crash_through():
    import sqlite3

    found = Refusals()
    with pytest.raises(KeyError):
        found.run("a", "p", _raise, KeyError("bug"))
    found.add("a", "p", Conflict("x"))
    with pytest.raises(sqlite3.OperationalError):
        found.run("a", "p", _raise, sqlite3.OperationalError("locked"))
    with pytest.raises(Conflict, match="^first$"):
        Refusals(collect=False).run("a", "p", _raise, Conflict("first"))


# -- 422 bodies ----------


def test_campaign_422_lists_each_field_error_with_path_and_code(world):
    env, client = world
    spec = _spec(env)
    del spec["stages"][0]["image"]
    spec["stages"][0]["max_duration_seconds"] = "soon"
    spec["stages"][1]["command"] = ["python"]
    spec["stages"][1]["inputs"][1]["paths"] = []
    del spec["stages"][1]["inputs"][1]["name"]
    response = _validate(env, client, spec, predecessors={"BAD KEY": "c"})
    assert response.status_code == 422
    body = response.json()
    assert body["detail"] == "Invalid request." and body["code"] == "invalid_request"
    found = dict((path, code) for code, path in _found(response))
    assert found["stages[0].image"] == "missing"
    assert "stages[0].max_duration_seconds" in found
    assert found["stages[1].command"] == "extra_forbidden"
    assert found["stages[1].inputs[1].paths"] == "too_short"  # no union tag in the path
    assert found["stages[1].inputs[1].name"] == "missing"
    assert found["predecessors.<key>"] == "string_pattern_mismatch"
    assert body["problem_count"] == len(body["problems"])
    assert all(set(item) == {"code", "path", "message"} for item in body["problems"])


def test_campaign_422_is_bounded_and_says_how_many_there_were(world):
    env, client = world
    spec = _spec(env)
    spec["stages"][0].update({f"extra{index}": index for index in range(30)})
    body = _submit(env, client, spec).json()
    assert len(body["problems"]) == MAX_REQUEST_PROBLEMS == 20
    assert body["problem_count"] == 30 and body["problems_truncated"] is True


def test_campaign_422_never_repeats_a_submitted_value(world):
    env, client = world
    spec = _spec(env)
    stage = spec["stages"][0]
    stage["env"] = {"API_TOKEN": SECRET}
    stage["api_key"] = SECRET
    stage["argv"] = [SECRET, {"nested": SECRET}]
    stage["image"] = SECRET
    stage["inputs"][0]["digest"] = SECRET
    stage["inputs"].append({"kind": SECRET, "name": "x"})
    spec["name"] = {"secret": SECRET}
    for response in (_validate(env, client, spec), _submit(env, client, spec)):
        assert response.status_code == 422 and response.json()["problem_count"] >= 5
        assert SECRET not in response.text
        assert '"input"' not in response.text and '"ctx"' not in response.text
    # An unusable version tag too: pydantic's own text for it repeats the submitted tag.
    response = _validate(env, client, {**env.spec(), "version": SECRET})
    assert response.status_code == 422 and SECRET not in response.text
    assert "expected tags" in response.json()["problems"][0]["message"]


def test_a_value_inside_a_custom_message_or_an_odd_key_is_redacted():
    error = ValueError(f"environment entry {SECRET!r} refused for stage train-long")
    raw = {"type": "value_error", "msg": f"Value error, {error}", "input": SECRET}
    body = {"spec": {"stages": [{"key": "train-long", "env": {"A": SECRET, SECRET + " !": "v"}}]}}
    content = request_error_body(
        [
            {**raw, "loc": ("body", "spec", "2", "stages", 0, "env"), "ctx": {"error": error}},
            {**raw, "loc": ("body", "spec", "2", "stages", 0, "env", SECRET + " !")},
        ],
        body,
    )
    text = json.dumps(content)  # serialisable although ctx held an exception
    assert SECRET not in text
    first, second = content["problems"]
    assert first["path"] == "stages[0].env" and "train-long" in first["message"]
    assert second["path"] == "stages[0].env.<key>"


def _value_error(message, *loc):
    return {"type": "value_error", "loc": ("body", *loc), "msg": f"Value error, {message}"}


def test_a_message_keeps_the_schemas_own_words(world):
    env, client = world
    claim = {"input": "data", "partition_digest": "a" * 64, "claim_scope": "final"}
    sealed = _v2_stage("score", [_snapshot()], evaluation={"final": True, "holdout": claim})
    fetch = {"url": "https://example.org/f", "sha256": "b" * 64, "max_bytes": 1, "name": "f"}
    many = _v2_stage(
        "fetch",
        [{"kind": "public_artifact", "name": f"p{n}", "files": [fetch]} for n in range(5)],
        argv=["python", "inputs", "public", "public_artifact"],
        env={"A": "private_derived"},
    )
    response = _validate(env, client, _v2(_v2_stage("a", [_snapshot()]), sealed, many))
    assert response.status_code == 422 and "<redacted>" not in response.text
    messages = {item["code"]: item["message"] for item in response.json()["problems"]}
    assert messages["holdout_public"] == (
        "Stage score: a sealed partition cannot be declared public"
    )
    assert messages["too_many_public_inputs"].endswith("more than 4 public_artifact inputs")
    # Pydantic's hint of the allowed literals too.
    spec = _v2(_v2_stage("a", [_snapshot(), {**_snapshot("other"), "data_class": "secret-ish"}]))
    (found,) = _validate(env, client, spec).json()["problems"]
    assert found["message"] == "Input should be 'public' or 'private_derived'"


def test_a_private_text_is_redacted_as_whole_words_only():
    body = {"spec": {"env": {"A": SECRET, "B": "declare", "C": "two\nlines", "D": "lines of text"}}}
    messages = [
        f"value {SECRET} and '{SECRET}', A={SECRET}.",
        "a sealed partition cannot be declared",
        f"got {body['spec']['env']['C']!r} of text",
        "two\nlines of text",  # overlapping private texts leave no remainder
    ]
    found = request_problems([_value_error(m, "spec") for m in messages], body)
    assert [item.message for item in found] == [
        "value <redacted> and '<redacted>', A=<redacted>.",
        messages[1],
        "got '<redacted>' of text",
        "<redacted>",
    ]


@pytest.mark.parametrize("field", ["key", "name", "path", "output", "profile"])
def test_an_environment_key_never_makes_its_value_a_name(field):
    for holder in (
        {"env": {field: SECRET}},
        {"argv": [{field: SECRET}]},
        {"provider_config": {"workload": {"env": {field: SECRET}}}},
    ):
        error = _value_error(f"refused {SECRET}", "spec")
        (found,) = request_problems([error], {"spec": {"stages": [holder]}})
        assert found.message == "refused <redacted>"


def test_only_the_listed_problems_are_redacted(monkeypatch):
    seen = []
    original = campaign_problems._redact

    def counted(messages, private):
        seen.append(len(messages))
        return original(messages, private)

    monkeypatch.setattr(campaign_problems, "_redact", counted)
    many = SpecProblems(Problem("c", f"stages[{n}]", f"{n} {SECRET}") for n in range(500))
    error = {**_value_error("x", "spec"), "ctx": {"error": many}}
    body = {"spec": {"env": {"A": SECRET}}}
    content = request_error_body([error], body)
    assert seen == [MAX_REQUEST_PROBLEMS]
    assert len(content["problems"]) == MAX_REQUEST_PROBLEMS and content["problem_count"] == 500
    assert content["problems"][19]["message"] == "19 <redacted>"
    # A stored refusal lists more, and holds no submitted text beyond what it lists either.
    found = request_problems([error], body)
    assert len(found) == 500 and SECRET not in repr(found)
    assert found[99].message == "99 <redacted>"


def test_a_deeply_nested_body_is_still_a_422(world):
    env, client = world
    depth = 900
    spec = {**_spec(env), "extra": json.loads('{"a":[' * depth + "1" + "]}" * depth)}
    response = _validate(env, client, spec)
    assert response.status_code == 422 and _found(response) == [("extra_forbidden", "extra")]
    nested = SECRET
    for _ in range(50_000):
        nested = {"a": [nested]}
    (found,) = request_problems([_value_error(f"got {SECRET}", "spec")], {"spec": nested})
    assert found.message == "got <redacted>"
    while isinstance(nested, dict):  # take it apart, so that nothing else has to recurse
        nested = nested.pop("a").pop()


def test_provider_config_problems_name_no_odd_key():
    stage = _v2_stage("a", [_snapshot()], provider="salad", runtime="salad-workload-v1")
    stage["provider_config"] = {SECRET + " !": 1, "extra": 1}
    found = [p for p in _problems(_v2(stage)).problems if p.code == "invalid_provider_config"]
    assert SECRET not in repr(found)
    paths = {p.path: p.message for p in found}
    assert "invalid provider_config <key>: " in paths["stages[0].provider_config.<key>"]
    assert "invalid provider_config extra: " in paths["stages[0].provider_config.extra"]


def test_malformed_json_on_a_campaign_route_is_a_plain_problem(world):
    env, client = world
    headers = {"Authorization": "Bearer synthetic-planner-token-" + "x" * 30, **DEST}
    response = client.post(
        f"/projects/{env.project['id']}/campaign-specs/validate",
        content=b'{"spec": ' + SECRET.encode(),
        headers={**headers, "Content-Type": "application/json"},
    )
    assert response.status_code == 422 and SECRET not in response.text
    assert _found(response) == [("json_invalid", "body")]


def test_query_errors_of_campaign_routes_are_located(world):
    env, client = world
    headers = {"Authorization": "Bearer synthetic-planner-token-" + "x" * 30, **DEST}
    response = client.get(f"/projects/{env.project['id']}/campaigns?limit=201", headers=headers)
    assert response.status_code == 422
    assert _found(response) == [("less_than_equal", "query.limit")]


def test_other_routes_keep_the_bare_422(world):
    env, client = world
    env.human()
    headers = {
        "Authorization": "Bearer synthetic-human-token-" + "x" * 30,
        "Idempotency-Key": "p1",
    }
    response = client.post("/projects", json={"name": "ok", "extra": SECRET}, headers=headers)
    assert response.status_code == 422 and response.json() == OLD_422
    response = client.post(
        f"/projects/{env.project['id']}/tasks", json={"campaigns": 1}, headers=headers
    )
    assert response.status_code == 422 and response.json() == OLD_422


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/campaigns/c1/approve", True),
        ("/projects/p/campaigns", True),
        ("/projects/p/campaign-specs/validate", True),
        ("/projects/p/standing-approvals", True),
        ("/projects/campaigns", False),
        ("/projects/p/tasks", False),
        ("/campaignsx", False),
        ("/x/campaigns/c1", False),
    ],
)
def test_which_paths_are_campaign_routes(path, expected):
    assert is_campaign_path(path) is expected


# -- alternates default ----------


def _alternates_world(tmp_path, retry=None, names=("gpu-alt", "gpu-third"), hold=10):
    world = SaladWorld(tmp_path)
    _multi(
        world, _alt("gpu-alt", route_max_seconds=1600), _alt("gpu-third", route_max_seconds=1700)
    )
    stage = salad_stage(world.env, max_duration_seconds=600, hold=hold)
    stage["salad"] = {**stage["salad"], "alternate_profiles": list(names)}
    if not names:
        del stage["salad"]["alternate_profiles"]
    stage["retry"] = {"max_attempts": 1, "infra_retries": 0, "startup_retries": 0, **(retry or {})}
    return world, salad_spec(world.env, [stage], budget_cap_cents=200)


def _store_submit(world, spec, key="k"):
    body = request_payload(models.SubmitCampaign(spec=spec))
    return world.env.store.submit_campaign(
        world.env.owner, world.env.project["id"], key, canonical_digest(body), body
    )


def _store_validate(world, spec):
    body = request_payload(models.SubmitCampaign(spec=spec))
    return world.env.store.validate_campaign_spec(world.env.owner, world.env.project["id"], body)


def test_listed_alternates_get_one_move_written_before_the_digest(tmp_path):
    world, spec = _alternates_world(tmp_path)
    checked = _store_validate(world, spec)
    status, submitted = _store_submit(world, spec)
    assert status == 201 and submitted["spec_digest"] == checked["spec_digest"]
    assert submitted["spec"]["stages"][0]["retry"]["max_class_fallbacks"] == 1
    # Visible to the approver, and exactly the digest of the same bound written by hand.
    assert submitted["infra_retry_policy"][0]["max_class_fallbacks"] == 1
    by_hand = copy.deepcopy(spec)
    by_hand["stages"][0]["retry"]["max_class_fallbacks"] = 1
    assert submitted["spec_digest"] == models.spec_digest(models.parse_spec(by_hand))
    # The same request replays from its record.
    assert _store_submit(world, spec) == (status, submitted)


@pytest.mark.parametrize("bound", [0, 2])
def test_an_explicit_bound_is_kept(tmp_path, bound):
    world, spec = _alternates_world(tmp_path, {"max_class_fallbacks": bound})
    if bound == 0:
        for call in (_store_validate, _store_submit):
            with pytest.raises(Conflict, match=r"retry\.max_class_fallbacks is 0"):
                call(world, spec)
        return
    _, submitted = _store_submit(world, spec)
    assert submitted["spec"]["stages"][0]["retry"]["max_class_fallbacks"] == 2


def test_stages_without_alternates_and_stored_specs_keep_their_digests(tmp_path):
    world, spec = _alternates_world(tmp_path, names=())
    parsed = models.parse_spec(spec)
    assert with_salad_infra_retry_default(parsed) is parsed
    # An explicit 0 without alternates stays out of the request, whose digest keys replays.
    spec["stages"][0]["retry"]["max_class_fallbacks"] = 0
    assert "max_class_fallbacks" not in json.dumps(author_spec_json(models.parse_spec(spec)))
    # Reading a stored spec applies no default, alternates or not.
    spec["stages"][0]["salad"]["alternate_profiles"] = ["gpu-alt"]
    stored = models.parse_spec(spec)
    text = json.dumps(stored.model_dump(mode="json"))
    assert models.spec_digest(models.parse_spec_json(text)) == models.spec_digest(stored)
    assert models.parse_spec_json(text).stages[0].retry.max_class_fallbacks == 0


def test_a_rerun_is_not_defaulted(tmp_path):
    """A re-run keeps its stored bound (``rerun``), whatever a fresh submit would write."""
    world, spec = _alternates_world(tmp_path)
    body = models.SubmitCampaign(spec=spec).model_dump(mode="json")
    with pytest.raises(StoreError, match=r"retry\.max_class_fallbacks is 0"):
        world.env.store.submit_campaign(
            world.env.owner,
            world.env.project["id"],
            "k",
            canonical_digest(body),
            body,
            lineage={"rerun_of": "campaign_x"},
        )
    assert world.env.events(RERUN_EVENT) == []


def test_a_default_that_does_not_fit_is_not_written(tmp_path):
    # Hold x (1 attempt + 2 reallocation retries + 1 move) is over the 100-cent task ceiling.
    world, spec = _alternates_world(tmp_path, hold=30)
    with pytest.raises(Conflict, match=r"retry\.max_class_fallbacks is 0"):
        _store_submit(world, spec)
