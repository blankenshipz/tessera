"""Server-side wave expansion: one template, arms x seeds, one labelled all-or-nothing submit."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from campaign_fixture import IMAGE, Env
from fastapi.testclient import TestClient
from mcp_required import require_mcp
from pydantic import ValidationError

from tessera_control import campaign_providers as cp
from tessera_control import campaign_wave
from tessera_control.api import create_app
from tessera_control.campaign_models import parse_spec, spec_digest
from tessera_control.campaign_wave import ExpandWave, expand_wave
from tessera_control.migrations import LATEST_SCHEMA_VERSION
from tessera_control.store import Conflict, canonical_digest

DEST = {"X-Agent-Destination": "planner.local"}
AGENT = ["campaign:submit", "campaign:read"]
ARMS = [
    {"name": "base", "params": {"rate": 0.1}},
    {"name": "wide", "params": {"rate": 0.5}},
]
SEEDS = [0, 1, 2]
VARIANTS = [(arm["name"], seed) for arm in ARMS for seed in SEEDS]


def make_env(tmp_path) -> Env:
    env = Env(tmp_path)
    configure(env)
    return env


def configure(env: Env) -> None:
    env.trust()
    cp.configure_providers({"local_docker": {"worker_principal_id": env.worker["id"]}})


def template(env: Env, *, stages: bool = False, **stage_fields) -> dict:
    """A version 2 template; with ``stages`` the stage key names its arm and seed."""
    stage = {
        "key": "train-{arm}-{seed}" if stages else "train",
        "runtime": "docker-cpu-v1",
        "provider": "local-docker",
        "image": IMAGE,
        "argv": ["python", "train.py", "--rate={rate}", "--seed", "{seed}"],
        "max_duration_seconds": 60,
        "max_exposure_cents": 2,
        "inputs": [
            {
                "kind": "snapshot",
                "name": "code",
                "snapshot_id": env.snapshot_id,
                "digest": env.snapshot_digest,
                "data_class": "public",
            }
        ],
        "outputs": [{"name": "data", "path": "data.json", "max_bytes": 1024}],
        "metrics": [{"name": "score", "path": "data.json", "json_pointer": "/score"}],
        **stage_fields,
    }
    return {
        "version": 2,
        "name": "synthetic {wave_label}" + ("" if stages else " {arm} s{seed}"),
        "budget_cap_cents": 20 if stages else 10,
        "deadline_seconds": 3600,
        "stages": [stage],
    }


def wave_body(env: Env, **overrides) -> dict:
    mode = overrides.get("mode", "campaigns")
    return {
        "template": template(env, stages=mode == "stages"),
        "wave_label": "wave-1",
        "arms": ARMS,
        "seeds": SEEDS,
        **overrides,
    }


def expand(body: dict):
    return expand_wave(ExpandWave.model_validate(body))


def codes(problems) -> set[str]:
    return {problem["code"] for problem in problems}


def headers(name: str, key: str | None = None) -> dict:
    found = {"Authorization": f"Bearer synthetic-{name}-token-" + "x" * 30}
    if name != "human":
        found.update(DEST)
    if key is not None:
        found["Idempotency-Key"] = key
    return found


def wave_path(env: Env, suffix: str = "") -> str:
    return f"/projects/{env.project['id']}/campaign-waves{suffix}"


def mcp_caller(env: Env, app, tmp_path, name: str):
    """Call MCP tools as the named credential against the in-process control API."""
    require_mcp()
    from tessera_mcp.client import ControlClient
    from tessera_mcp.config import Config
    from tessera_mcp.server import create_server

    reference = tmp_path / f"{name}.token"
    reference.write_text(f"synthetic-{name}-token-" + "x" * 30)
    reference.chmod(0o600)
    client = ControlClient(
        Config("http://127.0.0.1:8765", reference, env.project["id"], "planner.local"),
        httpx.ASGITransport(app=app),
    )
    server = create_server(client, campaign_tools=True, campaign_actions=frozenset(AGENT))

    def call(tool, **arguments):
        result = asyncio.run(server.call_tool(tool, arguments))
        return result[1] if isinstance(result, tuple) else result

    return call


# -- expansion ----------------------------------------------------------------------------------


def test_campaigns_mode_gives_one_labelled_campaign_per_arm_and_seed(tmp_path):
    env = make_env(tmp_path)
    items, problems = expand(wave_body(env, wave_budget_ceiling=60))
    assert problems == []
    assert [(item.arm, item.seed) for item in items] == VARIANTS
    for item in items:
        assert item.spec["metadata"] == {
            "wave_label": "wave-1",
            "arm": item.arm,
            "seed": item.seed,
            "wave_budget_ceiling": 60,
        }
        rate = {"base": "0.1", "wide": "0.5"}[item.arm]
        assert item.spec["stages"][0]["argv"][2:] == [f"--rate={rate}", "--seed", str(item.seed)]
        assert item.spec["name"] == f"synthetic wave-1 {item.arm} s{item.seed}"
    digests = [spec_digest(parse_spec(item.spec)) for item in items]
    assert len(set(digests)) == 6
    again, _ = expand(wave_body(env, wave_budget_ceiling=60))
    assert [item.spec for item in again] == [item.spec for item in items]


def test_stages_mode_gives_one_campaign_and_keeps_shared_stages_single(tmp_path):
    env = make_env(tmp_path)
    body = wave_body(env, mode="stages")
    shared = {**body["template"]["stages"][0], "key": "prep", "argv": ["python", "prep.py"]}
    varying = body["template"]["stages"][0]
    varying["inputs"] = [
        *varying["inputs"],
        {"kind": "stage", "name": "prep", "stage": "prep", "outputs": ["data"]},
    ]
    body["template"]["stages"].insert(0, shared)
    ((item,), problems) = expand(body)
    assert problems == []
    assert [stage["key"] for stage in item.spec["stages"]] == [
        "prep",
        *(f"train-{arm}-{seed}" for arm, seed in VARIANTS),
    ]
    assert item.spec["metadata"] == {"wave_label": "wave-1"}
    assert parse_spec(item.spec).metadata.wave_label == "wave-1"


def test_substitution_reaches_env_and_leaves_shell_json_and_escapes_alone(tmp_path):
    env = make_env(tmp_path)
    body = wave_body(env)
    stage = body["template"]["stages"][0]
    stage["env"] = {"SEED": "{seed}", "RATE": "{rate}"}
    stage["argv"] = ["sh", "-c", 'echo ${HOME} {{seed}} {} {"a": {"b": 1}} {arm}']
    # A value that looks like a placeholder is text: replacement is a single pass.
    body["arms"] = [{"name": "a", "params": {"rate": "{seed}"}}]
    items, problems = expand(body)
    assert problems == []
    first = items[1].spec["stages"][0]
    assert first["env"] == {"SEED": "1", "RATE": "{seed}"}
    assert first["argv"][2] == 'echo ${HOME} {seed} {} {"a": {"b": 1}} a'


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"arms": []}, "arms_empty"),
        ({"seeds": []}, "seeds_empty"),
        ({"seeds": [1, 1]}, "seed_duplicate"),
        ({"seeds": [-1]}, "seed_invalid"),
        ({"seeds": list(range(33))}, "wave_too_large"),
        ({"arms": [ARMS[0], ARMS[0]]}, "arm_duplicate"),
        ({"arms": [{"name": "no spaces", "params": {"rate": 1}}]}, "arm_invalid"),
        ({"arms": [{"name": "a", "params": {"rate": 1, "seed": 2}}]}, "parameter_invalid"),
        ({"arms": [{"name": "a", "params": {"rate": 1, "typo": 2}}]}, "parameter_unused"),
        ({"arms": [{"name": "a"}]}, "placeholder_unknown"),
        ({"wave_label": ""}, "wave_label_invalid"),
        ({"wave_label": "a/b"}, "wave_label_invalid"),
        ({"wave_label": "wave-1\n"}, "wave_label_invalid"),
        ({"template": {"version": 2}}, "template_invalid"),
    ],
)
def test_bad_requests_are_named(tmp_path, change, code):
    items, problems = expand(wave_body(make_env(tmp_path), **change))
    assert code in codes(problems) and items == []


@pytest.mark.parametrize(
    "value",
    ["x" * 4097, 2**63, -(2**63) - 1, 10**400, 10**5000],
    # Explicit ids: pytest would call str() on 10**5000, over Python's 4300-digit limit.
    ids=["long-string", "2**63", "-(2**63)-1", "10**400", "10**5000"],
)
def test_an_oversized_parameter_is_a_validation_error(tmp_path, value):
    # 2**63 must be refused, not turned into a float: a strict float accepts an int.
    body = wave_body(make_env(tmp_path), arms=[{"name": "a", "params": {"rate": value}}])
    with pytest.raises(ValidationError):
        ExpandWave.model_validate(body)


@pytest.mark.parametrize("value", ["x" * 4096, 2**63 - 1, -(2**63), True, 0.5, 1e300])
def test_parameters_at_the_bounds_keep_their_type(tmp_path, value):
    body = wave_body(make_env(tmp_path), arms=[{"name": "a", "params": {"rate": value}}])
    kept = ExpandWave.model_validate(body).arms[0].params["rate"]
    assert (type(kept), kept) == (type(value), value)
    items, problems = expand(body)
    text = value if isinstance(value, str) else json.dumps(value)
    assert problems == [] and items[0].spec["stages"][0]["argv"][2] == f"--rate={text}"


@pytest.mark.parametrize("suffix", ["/expand", ""])
def test_oversized_parameters_answer_422(tmp_path, suffix):
    env = make_env(tmp_path)
    env.agent(AGENT, "alice")
    client = TestClient(create_app(env.state))
    for index, value in enumerate(("x" * 4097, 2**63, 10**400)):
        body = wave_body(env, arms=[{"name": "a", "params": {"rate": value}}])
        response = client.post(
            wave_path(env, suffix), json=body, headers=headers("alice", f"k{index}")
        )
        assert response.status_code == 422
    assert env.query("SELECT count(*) AS n FROM campaigns")[0]["n"] == 0


@pytest.mark.parametrize("mode", ["campaigns", "stages"])
def test_render_amplification_is_refused_before_rendering(tmp_path, monkeypatch, mode):
    env = make_env(tmp_path)
    body = wave_body(env, mode=mode, seeds=list(range(32)))
    body["arms"] = [{"name": name, "params": {"rate": "x" * 4096}} for name in ("a", "b")]
    body["template"]["stages"][0]["argv"] = ["{rate}" * 10_000, "{seed}"]

    def never(*_):
        raise AssertionError("rendered an oversized wave")

    monkeypatch.setattr(campaign_wave, "_render", never)
    items, problems = expand(body)
    assert items == [] and codes(problems) == {"wave_too_large"}


def test_the_size_estimate_covers_literals_and_empty_containers(tmp_path):
    # No parameter is large here: the template itself, repeated 64 times, is.
    env = make_env(tmp_path)
    for filler in ("x" * 300_000, [[] for _ in range(40_000)]):
        body = wave_body(env, seeds=list(range(32)))
        body["template"]["filler"] = filler
        items, problems = expand(body)
        assert items == [] and codes(problems) == {"wave_too_large"}


@pytest.mark.parametrize("mode", ["campaigns", "stages"])
def test_a_full_size_wave_of_large_specs_is_not_refused(tmp_path, mode):
    env = make_env(tmp_path)
    body = wave_body(env, mode=mode, seeds=list(range(32)))
    argv = body["template"]["stages"][0]["argv"]
    argv += ["x" * 4000] * 40  # 160 KB of text in each of the 64 variants
    items, problems = expand(body)
    assert problems == [] and len(items) == (64 if mode == "campaigns" else 1)


def test_unknown_placeholder_problems_are_bounded(tmp_path):
    env = make_env(tmp_path)
    # Few enough names to be listed, more than the number listed, and one of them very long.
    unknown = ["{" + "y" * 100_000 + "}", *(f"{{z{n}}}" for n in range(59))]
    body = wave_body(env)
    body["template"]["stages"][0]["argv"] += unknown
    _, problems = expand(body)
    assert codes(problems) == {"placeholder_unknown"}
    assert len(problems) == len(ARMS) * campaign_wave.MAX_WAVE_ERRORS
    assert all(len(problem["message"]) < 500 for problem in problems)
    # In stages mode the campaign's own fields are reported once, not per arm.
    body = wave_body(env, mode="stages")
    body["template"]["name"] = " ".join(unknown)
    _, problems = expand(body)
    assert codes(problems) == {"placeholder_unknown"}
    assert len(problems) == campaign_wave.MAX_WAVE_ERRORS
    assert all(len(problem["message"]) < 500 for problem in problems)


@pytest.mark.parametrize("mode", ["campaigns", "stages"])
@pytest.mark.parametrize("place", ["name", "argv"])
def test_too_many_distinct_placeholders_are_one_problem(tmp_path, mode, place):
    arms = [{"name": f"a{n}", "params": {"rate": n}} for n in range(64)]
    body = wave_body(make_env(tmp_path), mode=mode, arms=arms, seeds=[0])
    many = "".join(f"{{z{n}}}" for n in range(50_000))
    if place == "name":
        body["template"]["name"] = many
    else:
        body["template"]["stages"][0]["argv"].append(many)
    items, problems = expand(body)
    assert items == [] and [problem["code"] for problem in problems] == ["placeholder_unknown"]
    assert len(problems[0]["message"]) < 500


def test_the_most_placeholders_an_arm_can_fill_are_accepted(tmp_path):
    extra = [f"p{n}" for n in range(campaign_wave.MAX_ARM_PARAMS - 1)]
    params = {"rate": 1, **dict.fromkeys(extra, 1)}
    body = wave_body(make_env(tmp_path), arms=[{"name": "a", "params": params}])
    body["template"]["stages"][0]["argv"] += [f"{{{name}}}" for name in extra]
    items, problems = expand(body)
    assert problems == [] and len(items) == len(SEEDS)
    body["template"]["stages"][0]["argv"].append("{one_more}")
    assert [problem["code"] for problem in expand(body)[1]] == ["placeholder_unknown"]


def test_the_template_is_not_checked_for_a_refused_request(tmp_path, monkeypatch):
    def never(*_):
        raise AssertionError("checked the template of a refused request")

    monkeypatch.setattr(campaign_wave, "_template_problems", never)
    items, problems = expand(wave_body(make_env(tmp_path), seeds=list(range(33))))
    assert items == [] and codes(problems) == {"wave_too_large"}


@pytest.mark.parametrize("mode", ["campaigns", "stages"])
def test_a_template_with_too_many_stages_is_refused(tmp_path, monkeypatch, mode):
    def never(*_):
        raise AssertionError("rendered a template with too many stages")

    monkeypatch.setattr(campaign_wave, "_render", never)
    body = wave_body(make_env(tmp_path), mode=mode)
    (stage,) = body["template"]["stages"]
    count = campaign_wave.MAX_STAGES_V2 + 1
    body["template"]["stages"] = [{**stage, "key": f"s{n}-{{arm}}-{{seed}}"} for n in range(count)]
    items, problems = expand(body)
    assert items == [] and [problem["code"] for problem in problems] == ["wave_too_large"]
    assert problems[0]["path"] == "template.stages"


def test_repeated_stage_keys_are_named_and_non_text_keys_are_left_to_the_spec_model(tmp_path):
    body = wave_body(make_env(tmp_path))
    (stage,) = body["template"]["stages"]
    body["template"]["stages"] = [stage, stage]
    _, problems = expand(body)
    assert codes(problems) == {"stage_key_duplicate"} and len(problems) == len(VARIANTS)
    body["template"]["stages"] = [{**stage, "key": ["train"]}] * 2
    assert expand(body)[1] == []


def test_every_request_problem_is_reported_at_once(tmp_path):
    _, problems = expand(wave_body(make_env(tmp_path), arms=[], seeds=[], wave_label="a b"))
    assert {"arms_empty", "seeds_empty", "wave_label_invalid"} <= codes(problems)


def test_an_axis_that_changes_no_work_is_refused(tmp_path):
    env = make_env(tmp_path)
    body = wave_body(env)
    body["template"]["stages"][0]["argv"] = ["python", "train.py", "--rate={rate}"]
    _, problems = expand(body)
    assert codes(problems) == {"placeholder_missing"} and "{seed}" in problems[0]["message"]
    body["template"]["stages"][0]["argv"] = ["python", "train.py", "--seed={seed}"]
    body["arms"] = [{"name": "a"}, {"name": "b"}]
    _, problems = expand(body)
    assert codes(problems) == {"placeholder_missing"} and "{arm}" in problems[0]["message"]


def test_template_structure_problems_are_named(tmp_path):
    env = make_env(tmp_path)
    body = wave_body(env, mode="stages")
    body["template"]["stages"][0]["key"] = "train"
    _, problems = expand(body)
    assert codes(problems) == {"stage_key_duplicate"}
    body = wave_body(env, mode="stages")
    body["template"]["name"] = "for {arm}"
    assert codes(expand(body)[1]) == {"placeholder_unknown"}
    body = wave_body(env)
    body["template"]["stages"][0]["env"] = {"{arm}": "1"}
    assert codes(expand(body)[1]) == {"placeholder_in_key"}
    body = wave_body(env)
    body["template"]["version"] = 1
    assert "template_version" in codes(expand(body)[1])
    body = wave_body(env)
    body["template"]["metadata"] = {"wave_label": "another"}
    assert codes(expand(body)[1]) == {"metadata_conflict"}
    body["template"]["metadata"] = {"wave_label": "{wave_label}", "arm": "{arm}"}
    assert expand(body)[1] == []


# -- the spec field ------------------------------------------------------------------------------


def test_metadata_is_omitted_when_absent_and_needs_no_schema_change(tmp_path):
    assert LATEST_SCHEMA_VERSION == 103
    env = make_env(tmp_path)
    (item, *_), _ = expand(wave_body(env))
    labelled = parse_spec(item.spec)
    plain = parse_spec({k: v for k, v in item.spec.items() if k != "metadata"})
    assert "metadata" not in plain.model_dump(mode="json")
    assert labelled.model_dump(mode="json")["metadata"] == {
        "wave_label": "wave-1",
        "arm": "base",
        "seed": 0,
    }
    assert spec_digest(labelled) != spec_digest(plain)
    for bad in ({}, {"wave_label": "a b"}, {"note": "x"}, {"seed": "1"}):
        with pytest.raises(ValueError):
            parse_spec({**item.spec, "metadata": bad})


# -- dry run and submit ---------------------------------------------------------------------------


def test_dry_run_checks_the_wave_and_stores_nothing(tmp_path):
    env = make_env(tmp_path)
    env.agent(AGENT, "alice")
    client = TestClient(create_app(env.state))
    url = wave_path(env, "/expand")
    response = client.post(url, json=wave_body(env), headers=headers("alice"))
    assert response.status_code == 200
    found = response.json()
    assert found["valid"] is True and found["campaign_count"] == 6 and found["stage_count"] == 6
    assert found["total_budget_cap_cents"] == 60
    assert found["existing_campaigns_with_label"] == 0
    # The runner holds one release per snapshot and worker, so concurrent siblings can collide.
    assert codes(found["warnings"]) == {"shared_input_release"}
    assert all("spec" not in item for item in found["campaigns"])
    full = client.post(
        url, json={**wave_body(env), "include_specs": True}, headers=headers("alice")
    ).json()
    specs = [item["spec"] for item in full["campaigns"]]
    assert [spec["metadata"]["seed"] for spec in specs] == [0, 1, 2, 0, 1, 2]
    stages = client.post(url, json=wave_body(env, mode="stages"), headers=headers("alice")).json()
    assert stages["valid"] is True
    assert (stages["campaign_count"], stages["stage_count"]) == (1, 6)
    assert stages["warnings"] == []
    assert env.query("SELECT count(*) AS n FROM campaigns")[0]["n"] == 0


def test_wave_submit_is_ordinary_submissions_under_one_key(tmp_path):
    env = make_env(tmp_path)
    alice = env.agent(AGENT, "alice")
    client = TestClient(create_app(env.state))
    body = wave_body(env, wave_budget_ceiling=60)
    preview = client.post(wave_path(env, "/expand"), json=body, headers=headers("alice")).json()
    response = client.post(wave_path(env), json=body, headers=headers("alice", "wave-key"))
    assert response.status_code == 201, response.text
    wave = response.json()
    assert wave["wave_label"] == "wave-1" and wave["wave_budget_ceiling"] == 60
    assert len(set(wave["campaign_ids"])) == wave["campaign_count"] == 6
    assert [(c["arm"], c["seed"]) for c in wave["campaigns"]] == VARIANTS
    assert [c["spec_digest"] for c in wave["campaigns"]] == [
        c["spec_digest"] for c in preview["campaigns"]
    ]
    rows = env.query("SELECT * FROM campaigns")
    assert {row["status"] for row in rows} == {"submitted"}
    assert {row["submitted_by_principal_id"] for row in rows} == {alice["id"]}
    assert env.query("SELECT count(*) AS n FROM campaign_approvals")[0]["n"] == 0
    assert len(env.events("campaign.submitted")) == 6
    # A replay answers from the record; the same key with another request is refused.
    again = client.post(wave_path(env), json=body, headers=headers("alice", "wave-key"))
    assert (again.status_code, again.json()) == (201, wave)
    other = client.post(
        wave_path(env), json={**body, "seeds": [7]}, headers=headers("alice", "wave-key")
    )
    assert other.status_code == 409
    assert env.query("SELECT count(*) AS n FROM campaigns")[0]["n"] == 6
    # The submitting agent still cannot approve any of them.
    first = wave["campaigns"][0]
    approve = client.post(
        f"/campaigns/{first['campaign_id']}/approve",
        json={
            "expected_revision": first["revision"],
            "expected_spec_digest": first["spec_digest"],
        },
        headers=headers("alice", "approve"),
    )
    assert approve.status_code == 403


def test_one_bad_spec_refuses_the_whole_wave_with_every_problem(tmp_path):
    env = make_env(tmp_path)
    env.agent(AGENT, "alice")
    client = TestClient(create_app(env.state))
    body = wave_body(env)
    # Only the second arm's snapshot digest is wrong: found by the reference checks.
    body["template"]["stages"][0]["inputs"][0]["digest"] = "{digest}"
    body["arms"] = [
        {"name": "base", "params": {"rate": 1, "digest": env.snapshot_digest}},
        {"name": "wide", "params": {"rate": 2, "digest": "b" * 64}},
    ]
    response = client.post(wave_path(env), json=body, headers=headers("alice", "k1"))
    assert response.status_code == 422
    found = response.json()
    assert found["code"] == "wave_invalid" and found["error_count"] == 3
    assert [(e["arm"], e["seed"]) for e in found["errors"]] == [("wide", s) for s in SEEDS]
    # A model error names the field and does not echo the rejected value.
    body = wave_body(env)
    body["template"]["deadline_seconds"] = 5
    errors = client.post(wave_path(env, "/expand"), json=body, headers=headers("alice")).json()
    assert errors["valid"] is False and errors["error_count"] == 6
    assert all(e["path"].endswith("deadline_seconds") for e in errors["errors"])
    over = client.post(
        wave_path(env),
        json=wave_body(env, wave_budget_ceiling=59),
        headers=headers("alice", "k2"),
    )
    assert [e["code"] for e in over.json()["errors"]] == ["wave_over_ceiling"]
    assert env.query("SELECT count(*) AS n FROM campaigns")[0]["n"] == 0
    assert env.events("campaign.submitted") == []


def test_a_refusal_found_only_inside_the_transaction_rolls_every_campaign_back(tmp_path):
    env = make_env(tmp_path)
    body = ExpandWave.model_validate(wave_body(env))
    submission_command = env.store.submission_command
    made = []

    def fail_the_last(project_id, payload, **extra):
        made.append(submission_command(project_id, payload, **extra))
        run, last = made[-1], len(made) == 6

        def command(connection, live):
            if last:
                raise Conflict("synthetic late refusal")
            return run(connection, live)

        return command

    env.store.submission_command = fail_the_last
    with pytest.raises(Conflict, match="late refusal"):
        campaign_wave.submit_wave(
            env.store, env.owner, env.project["id"], "k", canonical_digest({"a": 1}), body
        )
    for table in ("campaigns", "campaign_stages"):
        assert env.query(f"SELECT count(*) AS n FROM {table}")[0]["n"] == 0
    assert env.events("campaign.submitted") == []


def test_wave_routes_need_the_submit_scope(tmp_path):
    env = make_env(tmp_path)
    env.agent(["campaign:read"], "reader")
    client = TestClient(create_app(env.state))
    for suffix in ("/expand", ""):
        response = client.post(
            wave_path(env, suffix), json=wave_body(env), headers=headers("reader", "k")
        )
        assert response.status_code == 403
    assert env.query("SELECT count(*) AS n FROM campaigns")[0]["n"] == 0


@pytest.mark.parametrize("mode", ["campaigns", "stages"])
def test_one_mcp_submit_and_one_read_cover_a_wave(tmp_path, mode):
    env = make_env(tmp_path)
    env.agent(AGENT, "alice")
    env.agent(AGENT, "bob")
    app = create_app(env.state)
    alice = mcp_caller(env, app, tmp_path, "alice")
    body = wave_body(env, mode=mode)
    assert alice("tessera_expand_campaign_wave", **body)["valid"] is True
    wave = alice("tessera_submit_campaign_wave", **body, idempotency_key="k")
    assert wave["stage_count"] == 6
    digest = alice("tessera_campaign_wave_results", wave_label="wave-1")
    assert [c["campaign_id"] for c in digest["campaigns"]] == wave["campaign_ids"]
    assert sum(len(c["stages"]) for c in digest["campaigns"]) == 6
    assert digest["status_counts"] == {"submitted": wave["campaign_count"]}
    # Another agent's wave of the same name is not visible, and answers like a missing one.
    with pytest.raises(Exception, match="404"):
        mcp_caller(env, app, tmp_path, "bob")("tessera_campaign_wave_results", wave_label="wave-1")


def test_the_mcp_submit_says_why_a_wave_was_refused(tmp_path):
    env = make_env(tmp_path)
    env.agent(AGENT, "alice")
    alice = mcp_caller(env, create_app(env.state), tmp_path, "alice")
    refused = alice("tessera_submit_campaign_wave", **wave_body(env, seeds=[]), idempotency_key="k")
    assert refused["submitted"] is False and codes(refused["errors"]) == {"seeds_empty"}
    assert "campaign_ids" not in json.dumps(refused)
