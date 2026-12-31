"""Series, experience-batch and compute-profile routes, checked against stored project state."""

import hashlib
import json
from types import SimpleNamespace

import pytest
from campaign_fixture import Env
from synthetic_module_fixture import insert_locked_synthetic_plan, synthetic
from test_campaign_holdout import _code, _labels, _spec, _stage
from test_fidelity_cascade_api import World, refused

from tessera_control import campaign_provider_worker as worker
from tessera_control import campaign_providers as providers
from tessera_control.artifact_lineage import ArtifactLineageStore
from tessera_control.candidate_sets import CandidateRow, build_candidate_set
from tessera_control.external_oracles import OracleSettlementArtifact
from tessera_control.research_modules import register_module, reset_modules
from tessera_control.store import canonical_digest


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


ADAPTIVE, FALLBACK = sha("adaptive code"), sha("fallback code")
DEST = {"X-Agent-Destination": "planner.local"}
PATHS = [
    "campaign-series/status",
    "campaign-series/plan-round",
    "experience-batches/admit",
    "compute-profiles/validate",
]


class Project(World):
    def __init__(self, env, scratch):
        super().__init__(env)
        self.base, self.scratch, self.serial = f"/projects/{self.project}/", scratch, 0
        self.lineage = ArtifactLineageStore(env.state)
        self.nodes = {}

    def unique(self, name):
        self.serial += 1
        return f"{name}-{self.serial}"

    def headers(self, name, actions=("campaign:read",)):
        self.env.agent(list(actions), name)
        return {"Authorization": f"Bearer synthetic-{name}-token-" + "x" * 30, **DEST}

    def finished(self, *scores, wave=None, cents=5, status="succeeded", held=0, actor=None):
        """Submit one finished campaign per score and return their ids."""
        ids = []
        for index, score in enumerate(scores):
            spec = {
                "version": 2,
                "name": "round",
                "budget_cap_cents": 10,
                "deadline_seconds": 3600,
                "stages": [_stage("measure", [_code(self.env)], "score")],
            }
            if wave is not None:
                spec["metadata"] = {"wave_label": wave, "arm": f"arm-{index}", "seed": 0}
            ident = self.env.submit(actor, spec)["id"]
            self.finish(ident, "measure", "score", score, cents=cents, status=status, held=held)
            ids.append(ident)
        return ids

    def finish(self, ident, stage, metric, score, *, cents=5, status="succeeded", held=0):
        attempt = self.attempt(ident, stage=stage)
        self.env.execute(
            "UPDATE campaign_stage_attempts SET measurements_json=?, settled_cents=? WHERE id=?",
            json.dumps([{"name": metric, "value": score}]),
            cents,
            attempt,
        )
        self.env.execute(
            "UPDATE campaigns SET status=?, settled_cents=?, held_cents=? WHERE id=?",
            *(status, cents, held, ident),
        )
        self.io(ident, stage, "output", sha(f"result {ident} {stage}"), attempt)

    def io(self, ident, stage, direction, sha256, attempt=None):
        self.env.execute(
            """INSERT INTO campaign_stage_io (id, org_id, project_id, campaign_id, stage_key,
            attempt_id, direction, name, kind, sha256, size_bytes, data_class, created_at)
            VALUES (?,?,?,?,?,?,?,'result','metrics',?,1,'public','2026-01-01T00:00:00Z')""",
            self.unique("io"),
            *(self.env.project["org_id"], self.project, ident, stage, attempt, direction, sha256),
        )

    def receipt(self, ident):
        body = {"campaign_id": ident}
        self.env.execute(
            "INSERT INTO campaign_receipts VALUES (?,?,?,'2026-01-01T00:00:00Z')",
            *(ident, json.dumps(body), canonical_digest(body)),
        )
        return canonical_digest(body)

    def node(self, sha256):
        if sha256 not in self.nodes:
            body = {
                "kind": "other",
                "sha256": sha256,
                "label": "synthetic",
                "origin": "external_import",
            }
            key = f"node-{sha256}"
            _, row = self.lineage.register_node(self.env.owner, self.project, key, body)
            self.nodes[sha256] = row["id"]
        return self.nodes[sha256]

    def edge(self, child, parent):
        body = {
            "child_node_id": self.node(child),
            "parent_node_id": self.node(parent),
            "relation": "derived_from",
            "rationale": "synthetic",
        }
        self.lineage.record_edge(self.env.owner, self.project, f"edge-{child}", body)

    def seal(self, sha256):
        holdout = dict(synthetic().example_experiment()["sealed_holdout"])
        holdout["snapshot"] = {"snapshot_id": self.unique("snap"), "digest": sha256}
        insert_locked_synthetic_plan(self.env.state / "tessera.sqlite3", sealed_holdout=holdout)

    def ask(self, path, body, headers=None):
        response = self.post(path, body, headers=headers)
        assert response.status_code == 200, response.text
        return response.json()


@pytest.fixture(scope="module")
def shared_world(tmp_path_factory):
    env = Env(tmp_path_factory.mktemp("series"))
    return Project(env, tmp_path_factory.mktemp("scratch"))


@pytest.fixture
def world(shared_world):
    env = shared_world.env
    env.trust()
    providers.configure_providers({"local_docker": {"worker_principal_id": env.worker["id"]}})
    reset_modules()
    register_module(synthetic())
    yield shared_world
    reset_modules()
    worker.register_from_config(None)


# --- Requests -------------------------------------------------------------------------


def series(**changes):
    return {
        "series_id": "series-1",
        "objective_name": "score",
        "objective_direction": "maximize",
        "search_space": {
            "parameters": [
                {"name": "rate", "kind": "continuous", "minimum": 0, "maximum": 1.0},
                {"name": "solver", "kind": "categorical", "allowed_values": ["fast", "exact"]},
            ],
            "candidate_source": "declared-grid",
            "allowed_oracle_levels": ["screen", "assay"],
        },
        "acquisition": {
            "method_id": "adaptive",
            "code_digest": ADAPTIVE,
            "objective_set_digest": sha("objectives"),
            "exploration_setting": 0.1,
            "uncertainty_calibrated": True,
            "min_calibration_coverage": 0.8,
            "fallback_method_id": "space-filling",
            "fallback_code_digest": FALLBACK,
        },
        "limits": {
            "max_rounds": 5,
            "max_candidates_per_round": 3,
            "max_spend_cents_per_round": 400,
            "max_total_spend_cents": 1000,
            "max_wall_clock_seconds": 86_400,
        },
        "stopping": {"patience_rounds": 3, "min_improvement_delta": 0.1},
        **changes,
    }


def settled(index, ids=None, **changes):
    return {
        "round_index": index,
        "proposal_digest": sha(f"proposal {index}"),
        "candidates_considered": 2,
        "metric_level": "screen",
        "calibration_coverage": 0.9,
        "used_fallback_acquisition": False,
        **({} if ids is None else {"campaign_ids": ids}),
        **changes,
    }


def proposal(index=0, inputs=(), **changes):
    return {
        "proposal_id": "proposal-1",
        "series_id": "series-1",
        "round_index": index,
        "acquisition_method_id": "adaptive",
        "acquisition_code_digest": ADAPTIVE,
        "input_visible_digests": list(inputs),
        "candidates": [
            {
                "candidate_id": "c1",
                "parameters": {"rate": 0.5, "solver": "fast"},
                "requested_oracle_level": "assay",
                "estimated_cost_cents": 100,
            }
        ],
        "proposed_at_epoch_s": 1_700_000_000,
        **changes,
    }


def plan(rounds=(), proposed=None, **changes):
    return {
        "series": series(),
        "rounds": list(rounds),
        "proposal": proposed or proposal(),
        "outstanding_request_digests": [],
        "oracle_level_min_cost_cents": None,
        **changes,
    }


def record(name, **changes):
    return {
        "record_id": name,
        "artifact_digest": sha(f"artifact {name}"),
        "source_id": "source-1",
        "generator_or_policy_digest": sha("policy"),
        "origin": "simulated",
        "outcome_labels": {"success": True, "reward": 0.5},
        "is_failure": False,
        "replay_level": "deterministic",
        "data_class": "private_derived",
        "evidence_status": "valid",
        **changes,
    }


def batch(*records, **changes):
    return {
        "batch_id": "batch-1",
        "consumer_attempt_id": "attempt-1",
        "consumer_kind": "training",
        "records": list(records),
        "admissions": [{"record_id": item["record_id"], "admitted": True} for item in records],
        "replay_level": "not_replayable",
        **changes,
    }


def compute(profile=None, provider=None, placement=None, budget=None):
    capabilities = ["cuda", "gpu-memory:24gb", "checkpointing"]
    return {
        "profile": {
            "profile_id": "profile-1",
            "kind": "batch_gpu",
            "topology": "colocated_simulation",
            "required_capabilities": capabilities,
            "allowed_gpu_classes": ["gpu-a"],
            "min_gpu_count": 1,
            "max_gpu_count": 2,
            "requires_low_latency": False,
            "max_lifetime_seconds": 7200,
            "rate_cents_per_hour": 250,
            "operator_approved": True,
            **(profile or {}),
        },
        "provider": {
            "provider_id": "provider-1",
            "reported_capabilities": capabilities,
            "supports_interruptible": False,
            "supports_dedicated": True,
            "gpu_classes": ["gpu-a", "gpu-b"],
            "max_gpus_per_host": 2,
            **(provider or {}),
        },
        "placement": {
            "interruptible": False,
            "gpu_class": "gpu-a",
            "gpu_count": 1,
            **(placement or {}),
        },
        "budget": {"available_budget_cents": 500} if budget is None else budget,
    }


BODIES = dict(
    zip(
        PATHS,
        ({"series": series(), "rounds": []}, plan(), batch(record("r")), compute()),
        strict=True,
    )
)


# --- Access ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", PATHS)
def test_routes_need_a_credential_the_project_and_the_scope(world, path):
    body = BODIES[path]
    for headers in ({"Authorization": "Bearer wrong"}, {"Authorization": "Bearer worker-token"}):
        refused(world.post(path, body, headers=headers), "unauthorized", 401)
    refused(world.client.post(world.base + path, json=body), "unauthorized", 401)
    outsider = {"Authorization": f"Bearer {world.env.other_org_human()['token']}"}
    refused(world.post(path, body, headers=outsider), "not_found", 404)
    refused(world.post(path, body, base="/projects/project_missing/"), "not_found", 404)
    unscoped = world.headers("unscoped", ["snapshot:read"])
    refused(world.post(path, body, headers=unscoped), "forbidden", 403)
    refused(world.post(path, {**body, "surprise": 1}), "invalid_request", 422)


def test_no_route_writes_to_the_database(world):
    def tables():
        names = world.env.query("SELECT name FROM sqlite_master WHERE type='table'")
        return {
            row["name"]: world.env.query(f'SELECT count(*) AS n FROM "{row["name"]}"')[0]["n"]
            for row in names
        }

    before = tables()
    for path, body in BODIES.items():
        world.ask(path, body)
    assert tables() == before


# --- Series status --------------------------------------------------------------------


def test_a_new_series_may_run(world):
    answer = world.ask(PATHS[0], BODIES[PATHS[0]])
    assert answer["accepted"] and not answer["decision"]["should_stop"]
    assert answer["decision"]["remaining_budget_cents"] == 1000
    assert answer["decision"]["plan_digest"] == answer["plan_digest"]


def test_status_reads_spend_metrics_and_counts_from_stored_campaigns(world):
    first = world.finished(0.2, 0.4, wave="status-wave")
    second = world.finished(0.9, cents=7)
    rounds = [settled(0, wave_label="status-wave"), settled(1, second)]
    answer = world.ask(PATHS[0], {"series": series(), "rounds": rounds})
    assert answer["accepted"], answer["refusals"]
    assert [item["spend_cents"] for item in answer["rounds"]] == [10, 7]
    assert [item["best_metric_value"] for item in answer["rounds"]] == [0.4, 0.9]
    assert sorted(answer["rounds"][0]["campaign_ids"]) == sorted(first)
    decision = answer["decision"]
    assert (decision["total_spend_cents"], decision["best_metric_value"]) == (17, 0.9)
    assert decision["attempt_accounting"]["campaigns_run"] == 3
    # No round names its plan, and that stays visible.
    assert {flag["code"] for flag in decision["history_flags"]} == {"round_not_bound_to_plan"}

    stopping = {"patience_rounds": 3, "min_improvement_delta": 0.1, "target_metric_value": 0.8}
    stopped = world.ask(PATHS[0], {"series": series(stopping=stopping), "rounds": rounds})
    assert stopped["decision"]["reasons"] == ["target_reached"]
    lower = series(objective_direction="minimize")
    best = world.ask(PATHS[0], {"series": lower, "rounds": rounds})["decision"]
    assert best["best_metric_value"] == 0.2


def test_the_caller_cannot_state_what_the_database_knows(world):
    for field in ("spend_cents", "best_metric_value", "campaigns_run", "settled_at_epoch_s"):
        body = {"series": series(), "rounds": [settled(0, ["x"], **{field: 0})]}
        refused(world.post(PATHS[0], body), "invalid_request", 422)


@pytest.mark.parametrize("state", [{"status": "running"}, {"held": 3}])
def test_an_unfinished_round_is_not_settled(world, state):
    ids = world.finished(0.2, **state)
    answer = world.ask(PATHS[0], {"series": series(), "rounds": [settled(0, ids)]})
    assert answer["reason_codes"] == ["round_not_settled"]
    assert answer["decision"] is None


def test_history_problems_are_refused_with_codes(world):
    ids = world.finished(0.2, 0.3)
    world.finished(0.2, 0.3, 0.4, wave="three-arms")
    cases = [
        ([settled(0, ids), settled(1, ids[:1])], "round_campaign_reused"),
        ([settled(0, [ids[0], ids[0]])], "round_campaign_reused"),
        ([settled(1, ids)], "round_sequence_invalid"),
        ([settled(0)], "round_campaigns_required"),
        ([settled(0, ids, wave_label="three-arms")], "round_campaigns_required"),
        ([settled(0, wave_label="three-arms")], "candidates_underreported"),
        ([settled(0, ids, series_plan_digest=sha("other"))], "round_plan_mismatch"),
        ([settled(0, ids, metric_level="unknown")], "oracle_level_not_allowed"),
        ([settled(0, ids, metric_stage_key="absent")], "metric_not_recorded"),
    ]
    for rounds, code in cases:
        answer = world.ask(PATHS[0], {"series": series(), "rounds": rounds})
        assert answer["reason_codes"] == [code], (code, answer["refusals"])
        assert not answer["accepted"]
    malformed = series(limits={**series()["limits"], "max_rounds": 0})
    answer = world.ask(PATHS[0], {"series": malformed, "rounds": []})
    assert answer["reason_codes"] == ["invalid_integer"]


def test_rounds_name_only_campaigns_the_caller_may_read(world):
    ids = world.finished(0.2)
    world.finished(0.2, wave="owners-wave")
    reader = world.headers("round-reader")
    for item in (settled(0, ids), settled(0, wave_label="owners-wave")):
        body = {"series": series(), "rounds": [item]}
        refused(world.post(PATHS[0], body, headers=reader), "not_found", 404)
        assert world.ask(PATHS[0], body)["accepted"]
    _, other = world.env.plain.create_project(
        world.env.owner, "elsewhere", sha("elsewhere"), {"name": "elsewhere"}
    )
    body = {"series": series(), "rounds": [settled(0, ids)]}
    refused(world.post(PATHS[0], body, base=f"/projects/{other['id']}/"), "not_found", 404)


def test_a_holdout_score_cannot_steer_the_search(world):
    env = world.env
    labels = _labels(SimpleNamespace(env=env, tmp=world.scratch), b"id,label\n7,1\n")
    ident = env.submit(spec=_spec(env, labels))["id"]
    world.finish(ident, "select", "val_score", 0.5)
    world.finish(ident, "final", "test_score", 0.6)
    spec = series(objective_name="test_score")
    body = {"series": spec, "rounds": [settled(0, [ident])]}
    assert world.ask(PATHS[0], body)["reason_codes"] == ["metric_not_recorded"]
    body["rounds"] = [settled(0, [ident], metric_stage_key="final")]
    assert world.ask(PATHS[0], body)["reason_codes"] == ["holdout_metric_not_allowed"]
    # Nor may its output be an input of the next proposal, unlike the selection stage's.
    rounds = [settled(0, [ident])]
    for stage, codes in (("select", []), ("final", ["input_not_visible"])):
        proposed = proposal(1, [sha(f"result {ident} {stage}")])
        answer = world.ask(
            PATHS[1], plan(rounds, proposed, series=series(objective_name="val_score"))
        )
        assert answer["reason_codes"] == codes, answer["refusals"]


# --- Round planning -------------------------------------------------------------------


def test_a_first_round_is_planned_with_its_wave_and_nothing_is_submitted(world):
    template = {
        "version": 2,
        "name": "round {arm} s{seed}",
        "budget_cap_cents": 10,
        "deadline_seconds": 3600,
        "stages": [_stage("measure", [_code(world.env)], "score", argv=["run", "{rate}{solver}"])],
    }
    wave = {"template": template, "wave_label": "planned-wave", "seeds": [0]}
    before = len(world.env.query("SELECT id FROM campaigns"))
    answer = world.ask(PATHS[1], plan(wave=wave))
    assert answer["accepted"], answer["refusals"]
    assert answer["round_plan"]["oracle_levels"] == ["assay"]
    assert answer["round_plan"]["submitted"] is False
    assert answer["wave_request"]["arms"] == [
        {"name": "c1", "params": {"rate": 0.5, "solver": "fast"}}
    ]
    expanded = world.post("campaign-waves/expand", answer["wave_request"])
    assert expanded.json()["valid"], expanded.text
    assert len(world.env.query("SELECT id FROM campaigns")) == before
    broken = world.ask(PATHS[1], plan(wave={**wave, "template": {}}))
    assert broken["reason_codes"] == ["template_invalid"]


def test_a_later_round_may_read_only_results_of_the_recorded_rounds(world):
    (ident,) = world.finished(0.5)
    rounds = [settled(0, [ident])]
    visible = sha(f"result {ident} measure")
    assert world.ask(PATHS[1], plan(rounds, proposal(1, [visible])))["accepted"]
    unlisted = sha(f"result {world.finished(0.9)[0]} measure")
    answer = world.ask(PATHS[1], plan(rounds, proposal(1, [visible, unlisted])))
    assert answer["reason_codes"] == ["input_not_visible"]


def test_a_sealed_output_is_never_visible(world):
    (ident,) = world.finished(0.5)
    output = sha(f"result {ident} measure")
    world.seal(output)
    answer = world.ask(PATHS[1], plan([settled(0, [ident])], proposal(1, [output])))
    assert answer["reason_codes"] == ["input_not_visible"]


def test_every_problem_of_a_proposal_is_reported(world):
    candidate = {**proposal()["candidates"][0], "parameters": {"rate": 2, "extra": 1}}
    proposed = proposal(3, candidates=[candidate], series_id="other")
    body = plan(
        proposed=proposed,
        outstanding_request_digests=[sha("open request")],
        oracle_level_min_cost_cents={"screen": 1, "assay": 500},
    )
    answer = world.ask(PATHS[1], body)
    assert set(answer["reason_codes"]) == {
        "series_mismatch",
        "external_request_outstanding",
        "adaptive_inputs_required",
        "round_index_mismatch",
        "parameter_out_of_range",
        "unknown_parameter",
        "missing_required_parameter",
        "estimated_cost_below_floor",
    }
    assert answer["validation"]["proposal_digest"] is None
    assert "round_plan" not in answer
    for missing in ("outstanding_request_digests", "oracle_level_min_cost_cents"):
        body = {key: value for key, value in plan().items() if key != missing}
        refused(world.post(PATHS[1], body), "invalid_request", 422)


def test_unproven_calibration_requires_the_fallback(world):
    ids = world.finished(0.5)
    rounds = [settled(0, ids, calibration_coverage=None)]
    answer = world.ask(PATHS[1], plan(rounds, proposal(1)))
    assert "fallback_acquisition_required" in answer["reason_codes"]
    fallback = proposal(1, acquisition_method_id="space-filling", acquisition_code_digest=FALLBACK)
    answer = world.ask(PATHS[1], plan(rounds, fallback))
    assert answer["accepted"] and answer["validation"]["uses_fallback_acquisition"]


def test_candidates_must_come_from_the_named_set(world):
    def pool(name):
        row = CandidateRow(candidate_id=name, content_digest=sha(name), outcome="not_evaluated")
        built = build_candidate_set(
            set_id="pool", level_id="screen", stage_key="measure", rows=[row]
        )
        return built.model_dump(mode="json")

    answer = world.ask(PATHS[1], plan(candidate_set=pool("c1")))
    assert answer["round_plan"]["candidate_set_digest"] == pool("c1")["content_digest"]
    answer = world.ask(PATHS[1], plan(candidate_set=pool("c2")))
    assert answer["reason_codes"] == ["candidate_not_in_set"]
    forged = {**pool("c1"), "content_digest": sha("forged")}
    answer = world.ask(PATHS[1], plan(candidate_set=forged))
    assert answer["reason_codes"] == ["candidate_set_invalid"]


def test_an_external_round_is_linked_through_stored_receipts_and_inputs(world):
    drafting, scoring = world.finished(0.1, 0.7)
    artifact = OracleSettlementArtifact(
        request_id=world.unique("request"),
        project_id=world.project,
        request_digest=sha("request"),
        protocol_digest=sha("protocol"),
        state="settled",
        receipts=({"item_id": "c1", "receipt_id": "r1", "receipt_digest": sha("receipt")},),
        missing_items=(),
        synthetic=True,
    )

    def ask(settlement=artifact, **changes):
        external = {
            "settlement": settlement.model_dump(mode="json"),
            "drafting_campaign_id": drafting,
            "scoring_campaign_id": scoring,
            "settled_cost_cents": 100,
            **changes,
        }
        item = settled(0, [drafting, scoring], metric_level="assay", external_oracle=external)
        inputs = [settlement.artifact_digest()]
        return world.ask(PATHS[1], plan([item], proposal(1, inputs)))

    assert ask()["reason_codes"] == ["round_not_settled"]  # no terminal receipt yet
    digests = [world.receipt(drafting), world.receipt(scoring)]
    assert ask()["reason_codes"] == ["settlement_not_pinned"]
    world.io(scoring, "measure", "input", artifact.artifact_digest())
    answer = ask()
    assert answer["accepted"], answer["refusals"]
    link = answer["rounds"][0]["external_oracle"]
    assert [link["drafting_receipt_digest"], link["scoring_receipt_digest"]] == digests
    assert answer["rounds"][0]["spend_cents"] == 110

    foreign = artifact.model_copy(update={"project_id": "project_other"})
    assert ask(foreign)["reason_codes"] == ["settlement_project_mismatch"]
    assert ask(drafting_campaign_id="campaign_x")["reason_codes"] == ["external_round_accounting"]
    assert ask(drafting_campaign_id=scoring)["reason_codes"] == ["scoring_campaign_not_separate"]


# --- Experience batches ---------------------------------------------------------------


def register(world, *records):
    for item in records:
        world.node(item["artifact_digest"])
        world.node(item["generator_or_policy_digest"])


def test_a_clean_batch_is_admitted_from_stored_lineage(world):
    item = record(world.unique("clean"))
    assert world.ask(PATHS[2], batch(item))["reason_codes"] == ["unknown_provenance"]
    register(world, item)
    answer = world.ask(PATHS[2], batch(item))
    assert answer["accepted"] and answer["authoritative"], answer["refusals"]
    assert answer["recorded"] is False
    export = world.client.get(world.base + "artifact-lineage/export", headers=world.owner).json()
    assert answer["lineage_export_digest"] == export["digest"]


@pytest.mark.parametrize("reverse", [False, True])
def test_a_sealed_holdout_in_stored_lineage_refuses_the_batch(world, reverse):
    item, holdout = record(world.unique("leak")), sha(world.unique("holdout"))
    register(world, item)
    world.seal(holdout)
    ends = [item["artifact_digest"], holdout]
    child, parent = reversed(ends) if reverse else ends
    world.edge(child, parent)
    code = "holdout_descends_from_admitted" if reverse else "holdout_contamination"
    answer = world.ask(PATHS[2], batch(item))
    assert answer["reason_codes"] == [code] and not answer["accepted"]
    assert answer["violations"][0]["holdout_digest"] == holdout
    # An agent learns that the record leaks, not which digest is sealed.
    text = world.post(PATHS[2], batch(item), headers=world.headers("batch-agent"))
    assert text.json()["reason_codes"] == [code]
    assert text.json()["violations"][0]["hop_count"] == 1
    assert holdout not in text.text


def test_lineage_of_another_project_proves_nothing_here(world):
    item = record(world.unique("foreign"))
    register(world, item)
    status, other = world.env.plain.create_project(
        world.env.owner, "lineage-other", sha("lineage-other"), {"name": "lineage-other"}
    )
    assert status == 201
    response = world.post(PATHS[2], batch(item), base=f"/projects/{other['id']}/")
    assert response.json()["reason_codes"] == ["unknown_provenance"]


def test_the_caller_cannot_supply_lineage_seals_or_authority(world):
    for field in ("lineage", "sealed_holdout_digests", "org_id", "authoritative"):
        body = batch(record("r"), **{field: []})
        refused(world.post(PATHS[2], body), "invalid_request", 422)


def test_failures_stay_visible_and_malformed_records_are_coded(world):
    good = record(world.unique("good"))
    failed = record(world.unique("failed"), is_failure=True)
    register(world, good, failed)
    entries = [
        {"record_id": good["record_id"], "admitted": True},
        {"record_id": failed["record_id"], "admitted": False},
    ]
    answer = world.ask(PATHS[2], batch(good, failed, admissions=entries))
    assert answer["reason_codes"] == ["failure_exclusion_reason_required"]
    entries[1]["exclusion_reason_code"] = "sensor_fault"
    answer = world.ask(PATHS[2], batch(good, failed, admissions=entries))
    assert answer["accepted"]
    assert answer["excluded_failure_reasons"] == {"sensor_fault": 1}
    physical = record("robot", origin="autonomous")
    answer = world.ask(PATHS[2], batch(physical))
    assert answer["reason_codes"] == ["physical_record_labeled_deterministic"]
    assert not answer["accepted"] and not answer["authoritative"]


# --- Compute profiles -----------------------------------------------------------------


def test_a_placement_and_its_full_lease_cost_are_accepted(world):
    answer = world.ask(PATHS[3], compute())
    assert answer["accepted"], answer["refusals"]
    assert answer["reservation"]["reserved_cents"] == 500
    assert answer["reservation"]["profile_digest"] == answer["profile_digest"]
    assert answer["budget_held"] is False


@pytest.mark.parametrize(
    ("changes", "codes"),
    [
        ({"budget": {"available_budget_cents": 499}}, ["insufficient_budget"]),
        ({"budget": {}}, ["budget_required"]),
        ({"profile": {"operator_approved": False}}, ["profile_not_approved"]),
        ({"provider": {"reported_capabilities": ["cuda"]}}, ["capability_not_reported"]),
        ({"placement": {"gpu_class": "gpu-b"}}, ["gpu_class_not_allowed"]),
        (
            {"placement": {"gpu_class": "gpu-z"}},
            ["gpu_class_not_allowed", "gpu_class_not_reported"],
        ),
        ({"placement": {"gpu_count": 3}}, ["gpu_count_not_allowed", "gpu_count_not_supported"]),
        ({"placement": {"interruptible": True}}, ["interruptible_not_supported"]),
        ({"profile": {"required_capabilities": ["cuda"]}}, ["capability_declaration_missing"]),
        ({"profile": {"kind": "quantum"}}, ["invalid_choice"]),
        ({"profile": {"topology": "external_multinode_job"}}, ["topology_mismatch"]),
    ],
)
def test_placement_and_budget_refusals_are_coded(world, changes, codes):
    answer = world.ask(PATHS[3], compute(**changes))
    assert not answer["accepted"]
    assert answer["reason_codes"] == codes


def test_a_campaign_budget_comes_from_its_live_ledger(world):
    ident = world.env.submit()["id"]
    rate = {"rate_cents_per_hour": 2}
    world.env.execute("UPDATE campaigns SET held_cents=3, settled_cents=3 WHERE id=?", ident)
    # The caller's larger figure cannot raise what is left of the cap: 10 - 3 - 3.
    stated = {"campaign_id": ident, "available_budget_cents": 1_000}
    answer = world.ask(PATHS[3], compute(rate, budget=stated))
    assert answer["accepted"]
    assert (answer["available_budget_cents"], answer["budget_source"]) == (4, "campaign")
    world.env.execute("UPDATE campaigns SET held_cents=4 WHERE id=?", ident)
    answer = world.ask(PATHS[3], compute(rate, budget=stated))
    assert answer["reason_codes"] == ["insufficient_budget"]
    reader = world.headers("budget-reader")
    body = compute({**rate, "operator_approved": False}, budget=stated)
    refused(world.post(PATHS[3], body, headers=reader), "not_found", 404)


def test_an_agent_cannot_approve_its_own_profile(world):
    agent = world.headers("profile-agent")
    answer = world.ask(PATHS[3], compute(), headers=agent)
    assert answer["reason_codes"] == ["operator_approval_not_accepted"]
    answer = world.ask(PATHS[3], compute({"operator_approved": False}), headers=agent)
    assert answer["reason_codes"] == ["profile_not_approved"]
