"""The compact results digest of one campaign and of a labelled wave; newest-first listing."""

from __future__ import annotations

import json
from urllib.parse import urlencode

import pytest
from campaign_fixture import Env
from campaign_runner_harness import World
from fastapi.testclient import TestClient
from test_campaign_wave import (
    AGENT,
    VARIANTS,
    configure,
    headers,
    make_env,
    mcp_caller,
    wave_body,
    wave_path,
)

from tessera_control.api import create_app
from tessera_control.campaign_models import FAILURE_CLASSES
from tessera_control.campaign_results_digest import (
    FAILURE_ORIGINS,
    MAX_OUTPUT_NAMES,
    MAX_STAGE_METRICS,
    failure_origin,
)
from tessera_control.tool_registry_platform import LOOP_CALLABLE_TOOLS, MCP_TOOLS


def _digest(client, campaign_id, name="human"):
    response = client.get(f"/campaigns/{campaign_id}/results-digest", headers=headers(name))
    assert response.status_code == 200, response.text
    return response.json()


def _wave(client, env, label="wave-1", name="human", query=""):
    return client.get(
        wave_path(env, f"/{label}/results-digest{query}"),
        headers=headers(name),
    )


def _attempt(env: Env, campaign_id: str, ident: str, stage="s1", number=1, **fields) -> None:
    row = {
        "id": ident,
        "campaign_id": campaign_id,
        "stage_key": stage,
        "attempt": number,
        "status": "succeeded",
        "hold_cents": 3,
        "settled_cents": 2,
        "revision": 1,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        **fields,
    }
    env.execute(
        f"INSERT INTO campaign_stage_attempts ({', '.join(row)}) "
        f"VALUES ({', '.join('?' * len(row))})",
        *row.values(),
    )


def _run_wave(world: World, **overrides) -> tuple[TestClient, dict]:
    """Submit a real wave over HTTP; ``_finish`` approves and runs it."""
    env = world.env
    configure(env)
    env.human("human")
    client = TestClient(create_app(env.state))
    response = client.post(
        wave_path(env), json=wave_body(env, **overrides), headers=headers("human", "wave")
    )
    assert response.status_code == 201, response.text
    return client, response.json()


def _finish(world: World, wave: dict) -> None:
    """Approve each campaign by its own digest and run it, one after another: they pin one
    snapshot, whose release a single campaign holds at a time."""
    for item in wave["campaigns"]:
        world.env.approve({**item, "id": item["campaign_id"]})
        world.tick_all(item["campaign_id"])


# -- failure origin ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("failure_class", "origin"),
    [
        ("infra_allocation_timeout", "infrastructure"),
        ("infra_a_class_added_later", "infrastructure"),
        ("salad_interrupted", "infrastructure"),
        ("undeclared_exit_code", "workload"),
        ("metrics_incomplete", "workload"),
        ("budget_refused", "spec"),
        ("missing_manifest", "platform_bookkeeping"),
        # The catch-alls do not say where the fault was, so neither does the digest.
        ("salad_not_passed", "unknown"),
        ("step_refused", "unknown"),
        ("never_heard_of_it", "unknown"),
        (None, "unknown"),
    ],
)
def test_failure_origin_of_a_class(failure_class, origin):
    assert failure_origin(failure_class) == origin


def test_failure_origin_covers_every_class_and_prefers_a_recorded_one():
    assert {failure_origin(name) for name in FAILURE_CLASSES} == set(FAILURE_ORIGINS)
    recorded = {"failure_origin": "platform_bookkeeping"}
    assert failure_origin("undeclared_exit_code", recorded) == "platform_bookkeeping"
    assert failure_origin("undeclared_exit_code", None, recorded) == "platform_bookkeeping"
    # A value outside the vocabulary is not passed on.
    assert failure_origin("undeclared_exit_code", {"failure_origin": "gremlins"}) == "workload"


# -- one campaign --------------------------------------------------------------------------------


def test_a_campaign_without_a_receipt_is_read_from_recorded_state(tmp_path):
    env = Env(tmp_path)
    env.human("human")
    campaign = env.submit()
    many = [{"name": f"m{i:03d}", "value": i} for i in range(MAX_STAGE_METRICS + 5)]
    _attempt(
        env,
        campaign["id"],
        "a1",
        status="failed_transient",
        failure_class="infra_allocation_timeout",
        settled_cents=1,
    )
    _attempt(
        env,
        campaign["id"],
        "a2",
        number=2,
        measurements_json=json.dumps([*many, {"name": "aa", "value": None}]),
    )
    _attempt(
        env,
        campaign["id"],
        "b1",
        stage="s2",
        status="failed_permanent",
        failure_class="undeclared_exit_code",
        failure_detail="private detail text",
        exit_code=9,
        measurements_json=json.dumps([{"name": "score", "value": 1}]),
    )
    for index in range(MAX_OUTPUT_NAMES + 3):
        env.execute(
            "INSERT INTO campaign_stage_io (id, org_id, project_id, campaign_id, stage_key, "
            "attempt_id, direction, name, kind, sha256, size_bytes, data_class, created_at) "
            "SELECT ?, org_id, project_id, id, 's1', 'a2', 'output', ?, 'file', ?, 1, "
            "'private_derived', '2026-01-01T00:00:00Z' FROM campaigns WHERE id=?",
            f"io{index}",
            f"out{index:02d}",
            "d" * 64,
            campaign["id"],
        )
    env.execute("UPDATE campaign_stages SET status='succeeded' WHERE stage_key='s1'")
    env.execute("UPDATE campaign_stages SET status='failed' WHERE stage_key='s2'")
    env.execute("UPDATE campaigns SET status='running', settled_cents=5, held_cents=1")
    client = TestClient(create_app(env.state))
    found = _digest(client, campaign["id"])
    assert (found["source"], found["receipt_digest"]) == ("recorded_state", None)
    assert (found["total_cost_cents"], found["held_cents"]) == (5, 1)
    assert found["wave_label"] is None and found["failure_origin"] is None  # still running
    first, second = found["stages"]
    assert first["attempt_count"] == 2 and first["cost_cents"] == 3
    assert len(first["final_metrics"]) == MAX_STAGE_METRICS and first["metrics_truncated"] is True
    assert "aa" not in first["final_metrics"]  # declared, never recorded
    assert first["output_count"] == MAX_OUTPUT_NAMES + 3
    assert len(first["output_names"]) == MAX_OUTPUT_NAMES
    assert (first["failure_class"], first["failure_origin"]) == (None, None)
    # A failed attempt's numbers are never final metrics.
    assert second["final_metrics"] == {} and second["output_names"] == []
    assert second["failure_class"] == "undeclared_exit_code"
    assert second["failure_origin"] == "workload"
    assert "private detail text" not in json.dumps(found)
    env.execute("UPDATE campaigns SET status='stopped', stop_reason='stage s2 failed'")
    stopped = _digest(client, campaign["id"])
    assert (stopped["failure_origin"], stopped["stop_reason"]) == ("workload", "stage s2 failed")


def test_a_stop_or_cancel_without_a_failed_stage_is_not_a_failure(tmp_path):
    env = Env(tmp_path)
    env.human("human")
    campaign = env.submit()
    client = TestClient(create_app(env.state))
    for status, origin in (("stopped", None), ("cancelled", None), ("failed", "unknown")):
        env.execute("UPDATE campaigns SET status=?", status)
        assert _digest(client, campaign["id"])["failure_origin"] == origin
    env.execute("UPDATE campaign_stages SET status='refused_budget' WHERE stage_key='s1'")
    refused = _digest(client, campaign["id"])
    assert refused["failure_origin"] == refused["stages"][0]["failure_origin"] == "spec"


# -- a wave --------------------------------------------------------------------------------------


def test_a_finished_wave_is_ingested_in_one_read(tmp_path):
    world = World(tmp_path)
    client, wave = _run_wave(world)
    # Each stage succeeds with its own score, except one that exits with an undeclared code.
    world.scenarios = [
        (9 if index == 5 else 0, {"data.json": json.dumps({"score": index})}) for index in range(6)
    ]
    _finish(world, wave)
    response = _wave(client, world.env)
    found = response.json()
    assert response.status_code == 200 and found["campaign_count"] == 6
    assert found["finished"] is True and found["truncated"] is False
    assert [c["campaign_id"] for c in found["campaigns"]] == wave["campaign_ids"]
    assert [(c["arm"], c["seed"]) for c in found["campaigns"]] == VARIANTS
    assert {c["source"] for c in found["campaigns"]} == {"receipt"}
    good = [c for c in found["campaigns"] if c["status"] == "succeeded"]
    (bad,) = (c for c in found["campaigns"] if c["status"] != "succeeded")
    assert found["status_counts"] == {"succeeded": 5, bad["status"]: 1}
    scores = {c["stages"][0]["final_metrics"]["score"] for c in good}
    assert len(scores) == 5 and scores < set(range(6))
    assert all(c["stages"][0]["output_names"] == ["data"] for c in good)
    assert all(c["failure_origin"] is None for c in good)
    assert bad["failure_origin"] == bad["stages"][0]["failure_origin"] == "workload"
    assert bad["stages"][0]["final_metrics"] == {}
    assert found["total_cost_cents"] == sum(c["total_cost_cents"] for c in found["campaigns"])
    # Compact: the whole wave is smaller than one full receipt per campaign.
    receipts = sum(
        len(client.get(f"/campaigns/{i}/receipt", headers=headers("human")).content)
        for i in wave["campaign_ids"]
    )
    assert len(response.content) < 6 * 1024 and len(response.content) * 3 < receipts
    one = _digest(client, wave["campaign_ids"][0])
    assert one["wave_label"] == "wave-1" and one["stages"] == found["campaigns"][0]["stages"]


def test_an_unverifiable_receipt_is_named_and_hides_nothing_else(tmp_path):
    world = World(tmp_path)
    client, wave = _run_wave(world, seeds=[0])
    _finish(world, wave)
    first, second = wave["campaign_ids"]
    for trigger in world.env.query(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='campaign_receipts'"
    ):
        world.env.execute(f"DROP TRIGGER {trigger['name']}")
    world.env.execute(
        "UPDATE campaign_receipts SET receipt_json=replace(receipt_json, '\"score\"', '\"scorf\"') "
        "WHERE campaign_id=?",
        first,
    )
    broken, fine = _wave(client, world.env).json()["campaigns"]
    assert broken == {
        "campaign_id": first,
        "status": "succeeded",
        "error": "receipt_digest_mismatch",
    }
    assert fine["campaign_id"] == second and fine["stages"][0]["final_metrics"] == {"score": 3}
    single = client.get(f"/campaigns/{first}/results-digest", headers=headers("human"))
    assert single.status_code == 409


def test_wave_pages_keep_whole_wave_totals_and_scope(tmp_path):
    env = make_env(tmp_path)
    env.human("human")
    env.agent(AGENT, "alice")
    env.agent(AGENT, "bob")
    env.agent(["context:read"], "plain")
    client = TestClient(create_app(env.state))
    body = wave_body(env)
    ids = client.post(wave_path(env), json=body, headers=headers("alice", "a")).json()[
        "campaign_ids"
    ]
    client.post(wave_path(env), json={**body, "seeds": [9]}, headers=headers("bob", "b"))
    page = _wave(client, env, name="alice", query="?offset=4&limit=1").json()
    assert (page["campaign_count"], page["budget_cap_cents"], page["truncated"]) == (6, 60, True)
    assert [c["campaign_id"] for c in page["campaigns"]] == ids[4:5]
    # Each agent sees, counts and totals its own campaigns only; a person sees all of them.
    assert _wave(client, env, name="bob").json()["campaign_count"] == 2
    assert _wave(client, env).json()["campaign_count"] == 8
    assert _wave(client, env, label="wave-2").status_code == 404
    assert _wave(client, env, name="plain").status_code == 403
    assert _wave(client, env, query="?limit=65").status_code == 422
    hidden = client.get(f"/campaigns/{ids[0]}/results-digest", headers=headers("bob"))
    missing = client.get("/campaigns/campaign_none/results-digest", headers=headers("bob"))
    assert (hidden.status_code, hidden.json()) == (missing.status_code, missing.json())
    assert hidden.status_code == 404


# -- listing and tools ---------------------------------------------------------------------------


def test_campaigns_are_listed_newest_first(tmp_path):
    env = Env(tmp_path)
    env.human("human")
    ids = [env.submit()["id"] for _ in range(4)]
    url = f"/projects/{env.project['id']}/campaigns"
    client = TestClient(create_app(env.state))

    def listed(query=""):
        body = client.get(url + query, headers=headers("human")).json()
        return [row["id"] for row in body["campaigns"]]

    assert listed() == ids[::-1]
    assert listed("?limit=2") == ids[:1:-1]
    assert listed("?offset=2&limit=2") == ids[1::-1]


def test_the_failure_table_counts_a_campaign_once_when_a_newer_one_shifts_the_pages(capsys):
    from types import SimpleNamespace

    from tessera_control.campaign_failure_table import run_failure_table

    rows = ["c3", "c2", "c1"]

    def transport(method, path, body, key):
        if "?offset=" not in path:
            return 200, {"id": path.rsplit("/", 1)[1], "attempts": []}
        offset = int(path.split("offset=")[1].split("&")[0])
        page = [
            {"id": i, "created_at": f"2026-01-0{i[1]}T00:00:00Z"} for i in rows[offset : offset + 2]
        ]
        if offset == 0:
            rows.insert(0, "c4")  # submitted between the two pages: c2 is read again
        return 200, {"campaigns": page}

    arguments = SimpleNamespace(
        limit=2, campaign_id=[], project_id="p", since=None, until="2026-01-03", format="json"
    )
    assert run_failure_table(arguments, transport) == 0
    assert json.loads(capsys.readouterr().out)["campaign_ids"] == ["c2", "c1"]


def test_result_reads_are_loop_callable_and_the_wave_submit_is_not():
    reads = {
        "tessera_campaign_results",
        "tessera_campaign_wave_results",
        "tessera_campaign_comparison",
        "tessera_expand_campaign_wave",
    }
    assert reads <= LOOP_CALLABLE_TOOLS
    assert {MCP_TOOLS[name].permission for name in reads} == {"read"}
    # The agent host charges its spend caps on tessera_submit_campaign alone.
    assert MCP_TOOLS["tessera_submit_campaign_wave"].permission == "propose"
    assert "tessera_submit_campaign_wave" not in LOOP_CALLABLE_TOOLS


def test_the_registry_serves_the_new_reads(tmp_path):
    from tessera_control.tool_registry import RunToolset, platform_registry

    env = Env(tmp_path)
    registry = platform_registry(create_app(env.state))
    names = [
        "tessera_campaign_results",
        "tessera_campaign_wave_results",
        "tessera_campaign_comparison",
        "tessera_expand_campaign_wave",
    ]
    RunToolset.build(registry, names)
    wave = registry.spec("tessera_campaign_wave_results").entry
    assert wave.loop_callable and not wave.mutates
    assert "project_id" not in wave.input_schema["properties"]  # bound by the loop


def test_comparison_takes_repeated_values_and_the_agent_loops_json_list(tmp_path):
    world = World(tmp_path)
    client, wave = _run_wave(world, mode="stages", seeds=[0, 1])
    (campaign_id,) = wave["campaign_ids"]
    alice = world.env.agent(AGENT, "alice")
    _finish(world, wave)
    url = f"/campaigns/{campaign_id}/comparison?"
    query = {
        "baseline": "train-base-0",
        "intervention": [f"train-wide-{seed}" for seed in (0, 1)],
        "metric": ["score"],
        "evaluation_input": ["code"],
    }
    repeated = client.get(url + urlencode(query, doseq=True), headers=headers("human"))
    # What ControlToolExecutor.direct sends for a list argument of a GET tool.
    encoded = {k: v if isinstance(v, str) else json.dumps(v) for k, v in query.items()}
    looped = client.get(url + urlencode(encoded), headers=headers("human"))
    assert (looped.status_code, looped.json()) == (repeated.status_code, repeated.json())
    assert repeated.status_code == 200, repeated.text
    for bad in ('["a"', "[1]", json.dumps(["s"] * 9)):
        found = client.get(
            url + urlencode({**encoded, "intervention": bad}), headers=headers("human")
        )
        assert found.status_code == 422
    # The MCP tool sends the repeated form and reaches the same answer.
    world.env.execute("UPDATE campaigns SET submitted_by_principal_id=?", alice["id"])
    call = mcp_caller(world.env, client.app, tmp_path, "alice")
    found = call("tessera_campaign_comparison", campaign_id=campaign_id, **query)
    assert found["interventions"] == repeated.json()["interventions"]
    assert call("tessera_campaign_results", campaign_id=campaign_id)["source"] == "receipt"
