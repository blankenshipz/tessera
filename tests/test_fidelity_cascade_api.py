"""Fidelity-cascade routes: stored commitments, one submission, recorded evidence, refusals."""

import hashlib
import json
import stat
from datetime import UTC, datetime

import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient
from test_campaign_holdout import _code, _stage

from tessera_control import campaign_provider_worker as worker
from tessera_control import campaign_providers as providers
from tessera_control.api import create_app
from tessera_control.candidate_sets import (
    CandidateSet,
    build_candidate_set,
    deserialize_candidate_set,
    serialize_candidate_set,
)
from tessera_control.fidelity_cascade import PromotionRecord, _record_digest, commit_audit_nonce
from tessera_control.fidelity_cascade_commands import KEY_FILE, _provider_method
from tessera_control.snapshots import SnapshotStore
from tessera_control.workspace import capture_workspace, inventory_digest

FOREIGN = "f" * 64
PUBLIC = {
    "data_class": "public",
    "license": "CC0-1.0",
    "source": "https://example.org/synthetic-fixture",
}


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def level(level_id, rank, stage_key, **changes):
    return {
        "level_id": level_id,
        "rank": rank,
        "estimates": [{"quantity": "score", "unit": "eV"}],
        "oracle_ref": "synthetic-oracle",
        "stage_key": stage_key,
        "unit_cost_cents": 1,
        "max_candidates": 40,
        "max_cents": 40,
        **changes,
    }


def rule(from_level="low", to_level="mid", **changes):
    return {
        "from_level": from_level,
        "to_level": to_level,
        "method": "top_k",
        "quota": 5,
        "objective_quantities": ["score"],
        "on_missing": "exclude",
        **changes,
    }


def cascade(*rules):
    return {
        "cascade_id": "cascade-1",
        "levels": [
            level("low", 0, "screen"),
            level("mid", 1, "refine"),
            level("top", 2, "confirm"),
        ],
        "rules": list(rules) or [rule(), rule("mid", "top", quota=2)],
    }


def candidates(count=30):
    return [
        {"candidate_id": f"c{index:02}", "content_digest": sha(f"c{index:02}")}
        for index in range(count)
    ]


class World:
    def __init__(self, env):
        self.env = env
        self.project = env.project["id"]
        self.base = f"/projects/{self.project}/fidelity-cascades"
        self.client = TestClient(create_app(env.state), raise_server_exceptions=False)
        header = (env.state / "owner.header").read_text().strip().split(": ", 1)[1]
        self.owner = {"Authorization": header}
        self.keys = 0

    def post(self, path="", body=None, *, headers=None, key=None, base=None):
        self.keys += 1
        headers = {**(headers or self.owner), "Idempotency-Key": key or f"cascade-{self.keys}"}
        return self.client.post((base or self.base) + path, json=body, headers=headers)

    def campaign(self, actor=None, *, inputs=None, **changes):
        inputs = inputs or [_code(self.env)]
        stages = [
            _stage(key, inputs, "score", **{"max_exposure_cents": 50, **changes})
            for key in ("screen", "refine", "confirm")
        ]
        spec = {
            "version": 2,
            "name": "cascade",
            "budget_cap_cents": 150,
            "deadline_seconds": 3600,
            "stages": stages,
        }
        return self.env.submit(actor, spec)["id"]

    def attempt(
        self, campaign_id, produced=None, *, number=1, status="succeeded", stage=None, stamp=None
    ):
        """Record a finished stage attempt and, like the runner, its output's digest."""
        stage = stage or produced.stage_key
        attempt_id = f"attempt-{campaign_id[-8:]}-{stage}-{number}"
        # The runner stores whole seconds.
        stamp = stamp or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.env.execute(
            """INSERT INTO campaign_stage_attempts (id, campaign_id, stage_key, attempt, status,
            hold_cents, revision, created_at, updated_at) VALUES (?,?,?,?,?,0,1,?,?)""",
            *(attempt_id, campaign_id, stage, number, status, stamp, stamp),
        )
        if produced is not None:
            self.env.execute(
                """INSERT INTO campaign_stage_io (id, org_id, project_id, campaign_id, stage_key,
                attempt_id, direction, name, kind, sha256, size_bytes, data_class, created_at)
                VALUES (?,?,?,?,?,?,'output','result','metrics',?,1,'public',?)""",
                f"io-{attempt_id}",
                self.env.project["org_id"],
                self.project,
                campaign_id,
                stage,
                attempt_id,
                hashlib.sha256(serialize_candidate_set(produced)).hexdigest(),
                stamp,
            )
        return attempt_id

    def admit(self, body=None, **changes):
        body = {
            "campaign_id": changes.pop("campaign_id", None) or self.campaign(),
            "cascade": body or cascade(),
            "candidates": candidates(),
            **changes,
        }
        response = self.post(body=body)
        assert response.status_code == 201, response.text
        return Run(self, response.json())


class Run:
    """One admitted cascade and an honest first stage."""

    def __init__(self, world, admission):
        self.world, self.admission = world, admission
        self.path = "/" + admission["admission_id"]
        self.campaign_id = admission["campaign_id"]
        self.sent = CandidateSet.model_validate(admission["server_sent_set"])

    def returned(self, sent=None, change=None, only=None, **extra):
        sent = sent or self.sent
        rows = []
        for index, row in enumerate(sent.rows):
            if only is not None and row.candidate_id not in only:
                continue
            values = {
                **row.model_dump(),
                "outcome": "evaluated",
                "estimates": {
                    "score": {
                        "quantity": "score",
                        "unit": "eV",
                        "level_id": sent.level_id,
                        "value": float(index),
                    }
                },
            }
            if change is not None:
                change(values)
            rows.append(type(row).model_validate(values))
        fields = {
            "set_id": "returned",
            "level_id": sent.level_id,
            "stage_key": sent.stage_key,
            "parent_set_digest": sent.content_digest,
        }
        return build_candidate_set(rows=rows, **{**fields, **extra})

    def body(self, returned, sent=None, to_level="mid", **extra):
        return {
            "to_level": to_level,
            "server_sent_set": (sent or self.sent).model_dump(mode="json"),
            "input_set": returned.model_dump(mode="json"),
            **extra,
        }

    def sample(self, returned, attempt_id, *, key=None, **extra):
        body = self.body(returned, promoting_attempt_id=attempt_id, **extra)
        return self.world.post(self.path + "/recomputation-sample", body, key=key)

    def promote(self, returned, *, key=None, **extra):
        return self.world.post(self.path + "/promotions", self.body(returned, **extra), key=key)

    def status(self):
        response = self.world.client.get(self.world.base + self.path, headers=self.world.owner)
        assert response.status_code == 200
        return response.json()

    def sampled(self, **changes):
        returned = self.returned(**changes)
        attempt = self.world.attempt(self.campaign_id, returned)
        response = self.sample(returned, attempt)
        assert response.status_code == 200, response.text
        return returned, attempt, response.json()

    def recomputed(self, sample, change=None, number=1, sent=None, campaign_id=None, stamp=None):
        """The runner never repeats a succeeded stage, so another campaign runs the sample."""
        again = self.returned(
            sent=sent, only=set(sample["candidate_ids"]), set_id="again", change=change
        )
        campaign_id = campaign_id or self.world.campaign()
        attempt = self.world.attempt(campaign_id, again, number=number, stamp=stamp)
        return {
            "recomputed_set": again.model_dump(mode="json"),
            "recomputation_attempt_id": attempt,
        }

    def promoted(self):
        returned, _, sample = self.sampled()
        evidence = self.recomputed(sample)
        response = self.promote(returned, **evidence)
        assert response.status_code == 201, response.text
        return returned, evidence, response.json()


@pytest.fixture(scope="module")
def shared_world(tmp_path_factory):
    """Building the application takes seconds, so the tests share it; each uses new campaigns."""
    return World(Env(tmp_path_factory.mktemp("cascade")))


@pytest.fixture
def world(shared_world):
    # Provider trust and workers are process state, so they are set for each test.
    env = shared_world.env
    env.trust()
    providers.configure_providers({"local_docker": {"worker_principal_id": env.worker["id"]}})
    yield shared_world
    worker.register_from_config(None)


def refused(response, code, status=409):
    assert response.status_code == status, response.text
    assert response.json()["code"] == code, response.text
    return response.json()


# --- Access ---------------------------------------------------------------------------


ROUTES = [
    ("POST", ""),
    ("POST", "/validate"),
    ("GET", "/cascade_x"),
    ("POST", "/cascade_x/recomputation-sample"),
    ("POST", "/cascade_x/promotions"),
    ("POST", "/cascade_x/promotions/verify"),
]


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_every_route_needs_a_control_credential(world, method, path):
    for headers in (
        {},
        {"Authorization": "Bearer wrong"},
        {"Authorization": "Bearer worker-token"},
    ):
        response = world.client.request(method, world.base + path, headers=headers, json={})
        refused(response, "unauthorized", 401)


def test_another_project_or_organization_sees_nothing(world):
    run = world.admit()
    admit = {"campaign_id": run.campaign_id, "cascade": cascade(), "candidates": candidates()}
    status, other = world.env.plain.create_project(
        world.env.owner, "other-project", sha("other"), {"name": "other"}
    )
    assert status == 201
    elsewhere = f"/projects/{other['id']}/fidelity-cascades"
    outsider = {"Authorization": f"Bearer {world.env.other_org_human()['token']}"}
    bodies = {"/validate": admit, "": admit}
    for path, body in bodies.items():
        refused(world.post(path, body, base=elsewhere), "not_found", 404)
        refused(world.post(path, body, headers=outsider), "not_found", 404)
    for base, headers in ((elsewhere, world.owner), (world.base, outsider)):
        response = world.client.get(base + run.path, headers=headers)
        refused(response, "not_found", 404)


def test_an_agent_needs_scopes_and_reaches_only_its_own_campaigns(world):
    env = world.env
    owners = world.admit()

    def headers(name):
        token = f"synthetic-{name}-token-" + "x" * 30
        return {"Authorization": f"Bearer {token}", "X-Agent-Destination": "planner.local"}

    env.agent(["campaign:read"], "reader")
    env.agent(["snapshot:read"], "stranger")
    submitter = env.agent(["campaign:read", "campaign:submit", "snapshot:read"], "submitter")
    get = world.client.get
    refused(get(world.base + owners.path, headers=headers("reader")), "not_found", 404)
    refused(get(world.base + owners.path, headers=headers("stranger")), "forbidden", 403)
    campaign_id = world.campaign(submitter)
    body = {"campaign_id": campaign_id, "cascade": cascade(), "candidates": candidates()}
    refused(world.post(body=body, headers=headers("reader")), "forbidden", 403)
    # An agent cannot lock a looser limit than the engine's default; a person can.
    loose = {**body, "cascade": cascade(rule(max_unevaluated_fraction=1.0), rule("mid", "top"))}
    refused(
        world.post(body=loose, headers=headers("submitter")), "unevaluated_fraction_not_allowed"
    )
    dry = world.post("/validate", loose, headers=headers("submitter")).json()
    assert [item["code"] for item in dry["refusals"]] == ["unevaluated_fraction_not_allowed"]
    assert world.post(body=body, headers=headers("submitter")).status_code == 201


# --- Admission ------------------------------------------------------------------------


def test_validation_reports_the_live_budget_and_stores_nothing(world):
    campaign_id = world.campaign()
    key = world.env.state / KEY_FILE
    before = world.env.query("SELECT count(*) AS n FROM events")[0]["n"], key.exists()
    body = {"campaign_id": campaign_id, "cascade": cascade(), "candidates": candidates()}
    good = world.post("/validate", body).json()
    assert good["valid"] and good["refusals"] == []
    assert good["budget"]["campaign_budget_cents"] == 150
    assert good["budget"]["levels_total_cents"] == 120
    assert "nonce" not in json.dumps(good)
    over = cascade()
    over["levels"][0]["max_cents"] = 51  # over the stored stage exposure cap
    bad = world.post("/validate", {**body, "cascade": over}).json()
    assert not bad["valid"]
    assert [item["code"] for item in bad["refusals"]] == ["cascade_admission_refused"]
    assert "exposure cap" in bad["refusals"][0]["detail"]
    after = world.env.query("SELECT count(*) AS n FROM events")[0]["n"], key.exists()
    assert after == before


def test_admission_commits_to_nonces_it_never_shows(world):
    run = world.admit()
    commitments = run.admission["audit_nonce_commitments"]
    assert set(commitments) == {"mid", "top"} and len(set(commitments.values())) == 2
    assert {row.outcome for row in run.sent.rows} == {"not_evaluated"}
    assert run.sent.content_digest == run.admission["server_sent_set_digest"]
    key = world.env.state / KEY_FILE
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    (event,) = world.env.query(
        "SELECT payload_json AS stored FROM events WHERE json_extract(payload_json,"
        "'$.admission_id')=?",
        run.admission["admission_id"],
    )
    (reply,) = world.env.query(
        "SELECT response_json AS stored FROM idempotency WHERE json_extract(response_json,"
        "'$.admission_id')=?",
        run.admission["admission_id"],
    )
    for text in (event["stored"], reply["stored"], json.dumps(run.admission)):
        assert key.read_text() not in text and '"audit_nonce"' not in text
    status = run.status()
    assert [item["state"] for item in status["rules"]] == ["committed", "committed"]
    assert [item["record"] for item in status["rules"]] == [None, None]


def test_admission_is_idempotent_and_happens_once_per_campaign(world):
    campaign_id = world.campaign()
    body = {"campaign_id": campaign_id, "cascade": cascade(), "candidates": candidates()}
    first = world.post(body=body, key="same")
    again = world.post(body=body, key="same")
    assert first.status_code == again.status_code == 201
    assert first.json() == again.json()
    other = {**body, "cascade": {**cascade(), "cascade_id": "another"}}
    refused(world.post(body=other), "cascade_already_admitted")


@pytest.mark.parametrize(
    "extra", ["audit_nonces", "audit_nonce_commitments", "campaign_budget_cents"]
)
def test_admission_accepts_no_nonce_commitment_or_budget_from_the_caller(world, extra):
    body = {"campaign_id": world.campaign(), "cascade": cascade(), "candidates": candidates()}
    refused(world.post(body={**body, extra: {"mid": "ab" * 32}}), "invalid_request", 422)


def test_admission_after_a_stage_started_is_refused(world):
    campaign_id = world.campaign()
    world.attempt(campaign_id, stage="screen", status="running")
    body = {"campaign_id": campaign_id, "cascade": cascade(), "candidates": candidates()}
    refused(world.post(body=body), "stage_already_started")


def test_admission_refuses_too_many_or_repeated_candidates(world):
    body = {"campaign_id": world.campaign(), "cascade": cascade(), "candidates": candidates(41)}
    refused(world.post(body=body), "level_cap_exceeded")
    body["candidates"] = candidates(2) + candidates(1)
    refused(world.post(body=body), "candidate_set_invalid")


# --- Submission and promotion ---------------------------------------------------------


def test_a_cascade_runs_through_both_levels_and_verifies(world):
    run = world.admit()
    returned, evidence, first = run.promoted()
    record = first["record"]
    assert first["primary_candidate_ids"] == [f"c{index}" for index in range(29, 24, -1)]
    assert record["audit_nonce_commitment"] == run.admission["audit_nonce_commitments"]["mid"]
    assert record["cascade_digest"] == run.admission["cascade_digest"]
    assert record["server_sent_set_digest"] == run.sent.content_digest
    assert record["input_set_digest"] == returned.content_digest
    assert record["output_set_digest"] == first["promoted_set"]["content_digest"]
    assert first["spent_cents"] == len(first["promoted_set"]["rows"])

    replay = {
        "server_sent_set": run.sent.model_dump(mode="json"),
        "input_set": returned.model_dump(mode="json"),
        "recomputed_set": evidence["recomputed_set"],
    }
    answer = world.post(run.path + "/promotions/verify", {"record": record, "replay": replay})
    assert answer.json()["verified"] and answer.json()["replayed"]
    changed = run.returned(change=lambda row: row.update(group_keys={}), set_id="other")
    replay["input_set"] = changed.model_dump(mode="json")
    answer = world.post(run.path + "/promotions/verify", {"record": record, "replay": replay})
    assert not answer.json()["verified"]
    assert answer.json()["refusals"][0]["code"] == "candidate_set_invalid"

    # The second level is sent exactly what the first promotion recorded.
    sent = CandidateSet.model_validate(first["promoted_set"])
    refined = run.returned(sent=sent)
    attempt = world.attempt(run.campaign_id, refined)
    sample = run.sample(refined, attempt, sent=sent, to_level="top")
    assert sample.status_code == 200, sample.text
    again = run.recomputed(sample.json(), sent=sent)
    second = run.promote(refined, sent=sent, to_level="top", **again)
    assert second.status_code == 201, second.text
    assert second.json()["record"]["audit_nonce"] != record["audit_nonce"]
    assert [item["state"] for item in run.status()["rules"]] == ["promoted", "promoted"]


def test_a_level_nothing_was_promoted_into_has_no_sent_set(world):
    run = world.admit()
    returned = run.returned()
    attempt = world.attempt(run.campaign_id, returned)
    response = run.sample(returned, attempt, to_level="top")
    refused(response, "server_sent_set_unavailable")
    refused(run.sample(returned, attempt, to_level="nowhere"), "unknown_level")


@pytest.mark.parametrize(
    "field",
    [
        "audit_nonce",
        "expected_audit_nonce_commitment",
        "rule",
        "max_unevaluated_fraction",
        "cascade",
    ],
)
def test_a_caller_cannot_supply_what_was_locked(world, field):
    run = world.admit()
    returned, attempt, _ = run.sampled()
    value = {field: sha("mine")}
    refused(run.sample(returned, attempt, **value), "invalid_request", 422)
    refused(run.promote(returned, **value), "invalid_request", 422)


def test_a_replaced_or_missing_server_key_cannot_answer_for_a_commitment(world):
    run = world.admit()
    returned = run.returned()
    attempt = world.attempt(run.campaign_id, returned)
    key = world.env.state / KEY_FILE
    original = key.read_text()
    try:
        key.write_text(sha("another key"))
        refused(run.sample(returned, attempt), "audit_nonce_unavailable")
        key.write_text("")
        refused(run.sample(returned, attempt), "audit_nonce_unavailable")
    finally:
        key.write_text(original)
    assert run.status()["rules"][0]["state"] == "committed"


def test_the_sent_set_must_be_the_one_the_server_built(world):
    run = world.admit()
    fewer = build_candidate_set(
        set_id=run.sent.set_id, level_id="low", stage_key="screen", rows=run.sent.rows[:-1]
    )
    returned = run.returned(sent=fewer)
    attempt = world.attempt(run.campaign_id, returned)
    refused(run.sample(returned, attempt, sent=fewer), "server_sent_set_mismatch")
    # Keeping the expected digest on altered content does not help.
    forged = fewer.model_copy(update={"content_digest": run.sent.content_digest})
    refused(run.sample(returned, attempt, sent=forged), "candidate_set_invalid")


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"change": lambda row: row.update(content_digest=FOREIGN)}, "candidate_identity_changed"),
        ({"change": lambda row: row.update(is_audit_arm=True)}, "candidate_identity_changed"),
        ({"parent_set_digest": FOREIGN}, "candidate_identity_changed"),
        ({"stage_key": "refine"}, "candidate_identity_changed"),
        (
            {"change": lambda row: row["estimates"]["score"].update(level_id="mid")},
            "fidelity_mixed",
        ),
    ],
)
def test_a_stage_cannot_change_what_a_candidate_is(world, changes, code):
    run = world.admit()
    returned = run.returned(**changes)
    refused(run.sample(returned, "attempt-any"), code)
    assert run.status()["rules"][0]["state"] == "committed"


def test_a_set_that_does_not_match_its_digest_is_refused(world):
    run = world.admit()
    returned = run.returned().model_copy(update={"content_digest": FOREIGN})
    assert (
        "content_digest mismatch"
        in refused(run.sample(returned, "attempt-any"), "candidate_set_invalid")["detail"]
    )


def test_results_must_be_outputs_a_succeeded_attempt_of_the_stage_recorded(world):
    run = world.admit()
    returned = run.returned()
    refused(run.sample(returned, "attempt-missing"), "not_found", 404)
    other = run.returned(set_id="unrecorded")
    attempt = world.attempt(run.campaign_id, returned)
    refused(run.sample(other, attempt), "stage_output_not_recorded")
    failed = world.attempt(run.campaign_id, returned, number=2, status="failed_permanent")
    refused(run.sample(returned, failed), "stage_attempt_not_succeeded")
    wrong_stage = world.attempt(run.campaign_id, stage="refine")
    refused(run.sample(returned, wrong_stage), "stage_attempt_mismatch")
    foreign = world.attempt(world.campaign(), returned)
    refused(run.sample(returned, foreign), "stage_attempt_mismatch")


def test_a_commitment_takes_one_submission_only(world):
    run = world.admit()
    refused(run.promote(run.returned()), "submission_required")
    returned, attempt, sample = run.sampled()
    assert run.sample(returned, attempt).json() == sample

    altered = run.returned(set_id="second-try")
    second = world.attempt(run.campaign_id, altered, number=2)
    body = refused(run.sample(altered, second), "nonce_commitment_spent")
    assert body["promotion_id"] == sample["promotion_id"]
    refused(run.promote(altered), "candidate_set_invalid")
    assert run.status()["rules"][0]["promotion_id"] == sample["promotion_id"]


def test_the_recomputation_is_required_and_must_come_from_another_attempt(world):
    run = world.admit()
    returned, attempt, sample = run.sampled()
    assert sample["recomputation_required"] and sample["candidate_ids"]
    refused(run.promote(returned), "recomputation_required")
    own = {
        "recomputed_set": returned.model_dump(mode="json"),
        "recomputation_attempt_id": attempt,
    }
    assert (
        "separate attempt"
        in refused(run.promote(returned, **own), "cascade_promotion_refused")["detail"]
    )
    claimed = run.returned(only=set(sample["candidate_ids"]), set_id="claimed")
    unrecorded = world.attempt(run.campaign_id, stage="screen", number=2)
    refused(
        run.promote(
            returned,
            recomputed_set=claimed.model_dump(mode="json"),
            recomputation_attempt_id=unrecorded,
        ),
        "stage_output_not_recorded",
    )


def data(world, digest=None):
    """A second pinned input. The store holds one snapshot, so another digest is patched in."""
    return {**_code(world.env), "name": "candidates", **({"digest": digest} if digest else {})}


def repin(world, campaign_id, **digests):
    """Give a stored campaign's inputs other pinned digests, as other snapshots would have."""
    (row,) = world.env.query("SELECT spec_json FROM campaigns WHERE id=?", campaign_id)
    spec = json.loads(row["spec_json"])
    for stage in spec["stages"]:
        for item in stage["inputs"]:
            item["digest"] = digests.get(item["name"], item["digest"])
    world.env.execute("UPDATE campaigns SET spec_json=? WHERE id=?", json.dumps(spec), campaign_id)
    return campaign_id


def test_a_matching_recomputation_from_another_campaign_is_accepted_and_recorded(world):
    run = world.admit()
    returned, _, sample = run.sampled()
    # Where it runs, what it may cost and how long it may take are not the method.
    other = world.campaign(max_exposure_cents=20, max_duration_seconds=90)
    evidence = run.recomputed(sample, campaign_id=other)
    done = run.promote(returned, key="other-campaign", **evidence)
    assert done.status_code == 201, done.text
    assert run.promote(returned, key="other-campaign", **evidence).json() == done.json()
    (event,) = world.env.query(
        """SELECT payload_json FROM events WHERE event_type='fidelity_cascade.promoted'
        AND json_extract(payload_json,'$.admission_id')=?""",
        run.admission["admission_id"],
    )
    stored = json.loads(event["payload_json"])
    assert stored["campaign_id"] == run.campaign_id
    assert stored["recomputation_campaign_id"] == other != run.campaign_id
    verify = world.post(run.path + "/promotions/verify", {"record": done.json()["record"]})
    assert verify.json()["verified"]


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"argv": ["python", "-c", "print(2)"]}, "argv"),
        ({"image": "python@sha256:" + "b" * 64}, "image"),
        (
            {"metrics": [{"name": "other", "path": "data.json", "json_pointer": "/score"}]},
            "metrics",
        ),
    ],
)
def test_a_recomputation_by_another_method_is_refused(world, changes, field):
    run = world.admit()
    returned, _, sample = run.sampled()
    evidence = run.recomputed(sample, campaign_id=world.campaign(**changes))
    body = refused(run.promote(returned, **evidence), "recomputation_method_mismatch")
    assert body["differing_fields"] == [field]
    # Nothing was compared, so the commitment is not spent.
    assert run.status()["rules"][0]["state"] == "submitted"
    assert run.promote(returned, **run.recomputed(sample)).status_code == 201


def test_a_provider_config_counts_only_where_it_decides_what_runs():
    workload = {"argv_template": ["run"], "env": {"SEED": "1"}, "workload_seconds": 60}
    config = {"profile": "small", "workload": workload}
    moved = {"profile": "large", "workload": {**workload, "workload_seconds": 90}}
    other = {"profile": "small", "workload": {**workload, "env": {"SEED": "2"}}}
    assert _provider_method(config) == _provider_method(moved)
    assert _provider_method(config) != _provider_method(other)
    # An adapted workload was checked against the stage itself when it was submitted.
    assert _provider_method({**config, "adapted": True}) == _provider_method({}) == {}


def test_only_the_candidate_input_of_a_recomputation_may_differ(world):
    def campaign(code_input="code", **digests):
        extra = {"code_input": code_input} if code_input else {}
        made = world.campaign(inputs=[_code(world.env), data(world)], **extra)
        return repin(world, made, **digests)

    run = world.admit(campaign_id=campaign())
    returned, _, sample = run.sampled()
    for digests in ({"code": FOREIGN}, {"code": FOREIGN, "candidates": FOREIGN}):
        evidence = run.recomputed(sample, campaign_id=campaign(**digests))
        body = refused(run.promote(returned, **evidence), "recomputation_method_mismatch")
        assert body["differing_fields"] == [f"inputs.{name}" for name in sorted(digests)]
    evidence = run.recomputed(sample, campaign_id=campaign(candidates=FOREIGN))
    assert run.promote(returned, **evidence).status_code == 201

    # If the spec does not say which input is the code, none may differ.
    run = world.admit(campaign_id=campaign(code_input=None))
    returned, _, sample = run.sampled()
    evidence = run.recomputed(sample, campaign_id=campaign(code_input=None, candidates=FOREIGN))
    refused(run.promote(returned, **evidence), "recomputation_method_mismatch")


def test_a_recomputation_created_before_its_sample_is_refused(world):
    run = world.admit()
    returned, _, sample = run.sampled()
    evidence = run.recomputed(sample, stamp="2026-01-01T00:00:00Z")
    refused(run.promote(returned, **evidence), "recomputation_before_sample")
    assert run.status()["rules"][0]["state"] == "submitted"


def test_a_dispute_spends_the_commitment_for_good(world):
    run = world.admit()
    returned, _, sample = run.sampled()

    def lower(row):
        row["estimates"]["score"]["value"] -= 1.0

    disputing = run.recomputed(sample, change=lower)
    body = refused(run.promote(returned, key="disputed", **disputing), "candidate_set_disputed")
    assert body["disputed_candidate_ids"] == sample["candidate_ids"]
    assert run.promote(returned, key="disputed", **disputing).json() == body
    # A recomputation that agrees comes too late.
    agreeing = run.recomputed(sample, number=3)
    refused(run.promote(returned, **agreeing), "nonce_commitment_spent")
    assert run.status()["rules"][0]["state"] == "disputed"


def test_the_locked_unevaluated_fraction_holds_and_the_refusal_spends_the_commitment(world):
    run = world.admit()

    def hide(row):
        if row["candidate_id"] < "c03":
            row.update(outcome="infrastructure_failed", estimates={})

    returned = run.returned(change=hide)
    attempt = world.attempt(run.campaign_id, returned)
    body = refused(run.sample(returned, attempt), "unevaluated_fraction_exceeded")
    assert body["requeued_candidate_ids"] == ["c00", "c01", "c02"]
    better = run.returned()
    second = world.attempt(run.campaign_id, better, number=2)
    refused(run.sample(better, second), "nonce_commitment_spent")


def test_leaving_rows_out_counts_against_the_same_limit(world):
    run = world.admit()
    returned = run.returned(only={f"c{index:02}" for index in range(3, 30)})
    attempt = world.attempt(run.campaign_id, returned)
    refused(run.sample(returned, attempt), "unevaluated_fraction_exceeded")


def test_each_level_pair_is_promoted_once_and_a_retry_repeats_the_answer(world):
    run = world.admit()
    returned, _, sample = run.sampled()
    evidence = run.recomputed(sample)
    first = run.promote(returned, key="promote", **evidence)
    assert first.status_code == 201
    assert run.promote(returned, key="promote", **evidence).json() == first.json()
    refused(run.promote(returned, **evidence), "promotion_already_recorded")
    events = world.env.query(
        """SELECT event_type FROM events WHERE event_type LIKE 'fidelity_cascade.%'
        AND json_extract(payload_json,'$.admission_id')=? ORDER BY cursor""",
        run.admission["admission_id"],
    )
    assert [row["event_type"].split(".")[1] for row in events] == [
        "admitted",
        "submitted",
        "promoted",
    ]


def test_external_proposals_are_bound_and_checked(world):
    external = rule(method="external_proposal", objective_quantities=[], audit_fraction=0.0)
    run = world.admit(cascade(external, rule("mid", "top", quota=2)))
    returned = run.returned()
    attempt = world.attempt(run.campaign_id, returned)
    refused(run.sample(returned, attempt), "external_proposal_refused")
    sample = run.sample(returned, attempt, external_proposed_ids=["c03", "c01"])
    assert sample.status_code == 200, sample.text
    reordered = run.sample(returned, attempt, external_proposed_ids=["c01", "c03"])
    refused(reordered, "nonce_commitment_spent")
    evidence = run.recomputed(sample.json())
    other = run.promote(returned, external_proposed_ids=["c01", "c03"], **evidence)
    refused(other, "cascade_promotion_refused")
    done = run.promote(returned, external_proposed_ids=["c03", "c01"], **evidence)
    assert done.json()["primary_candidate_ids"] == ["c03", "c01"]


# --- The sets as pinned inputs ----------------------------------------------------------


class Delivery:
    """Campaigns that receive each set as a pinned file, and stages that read only that file."""

    def __init__(self, world, folder):
        self.world, self.folder, self.count = world, folder, 0

    def pin(self, text, only=None):
        """Adopt a real snapshot with the set and, for a recomputation, the ids to evaluate."""
        self.count += 1
        root = self.folder / f"input-{self.count}"
        root.mkdir()
        (root / "sent.json").write_bytes(text.encode())
        (root / "only.json").write_text(json.dumps(only))
        capture = capture_workspace(root.absolute())
        digest = inventory_digest(capture.inventory)
        status, snapshot = SnapshotStore(self.world.env.state).adopt_snapshot(
            self.world.env.owner,
            self.world.project,
            f"adopt-{self.world.keys}-{self.folder.name}-{self.count}",
            digest,
            capture,
            data_class=PUBLIC,
        )
        assert status == 201
        return {
            "kind": "snapshot",
            "name": "candidates",
            "snapshot_id": snapshot["id"],
            "digest": digest,
            "data_class": "public",
        }

    def campaign(self, *keys, pinned, **changes):
        """Stages ``keys``. The first reads the pinned set, any other an earlier stage's output."""
        code = _code(self.world.env)
        stages = []
        for index, key in enumerate(keys):
            source = pinned
            if index:
                source = {
                    "kind": "stage",
                    "name": "candidates",
                    "stage": keys[index - 1],
                    "outputs": ["result"],
                }
            extra = {"max_exposure_cents": 50, "code_input": "code", **changes}
            stages.append(_stage(key, [code, source], "score", **extra))
        spec = {
            "version": 2,
            "name": "cascade",
            "budget_cap_cents": 150,
            "deadline_seconds": 3600,
            "stages": stages,
        }
        return self.world.env.submit(None, spec)["id"]

    def execute(self, campaign_id, stage, **options):
        """Do what the stage's program does: evaluate the delivered set. It sees nothing else."""
        (row,) = self.world.env.query("SELECT spec_json FROM campaigns WHERE id=?", campaign_id)
        (spec,) = [item for item in json.loads(row["spec_json"])["stages"] if item["key"] == stage]
        (item,) = [item for item in spec["inputs"] if item["name"] == "candidates"]
        files = {
            row["relative_path"]: bytes(row["content"])
            for row in self.world.env.query(
                "SELECT relative_path, content FROM snapshot_files WHERE snapshot_id=?",
                item["snapshot_id"],
            )
        }
        sent = deserialize_candidate_set(files["sent.json"])
        only = json.loads(files["only.json"])
        # ``returned`` uses nothing of the run when it is given a set.
        produced = Run.returned(None, sent=sent, only=only, set_id="again" if only else "returned")
        return produced, self.world.attempt(campaign_id, produced, **options)

    def recompute(self, stage, text, sample, **changes):
        pinned = self.pin(text, only=sample["candidate_ids"])
        produced, attempt = self.execute(self.campaign(stage, pinned=pinned, **changes), stage)
        return {
            "recomputed_set": produced.model_dump(mode="json"),
            "recomputation_attempt_id": attempt,
        }

    def start(self):
        """Pin the first set before there is a campaign, submit, admit and run the first level."""
        plan = {"cascade": cascade(), "candidates": candidates()}
        dry = self.world.post("/validate", plan).json()
        assert dry["valid"] and not dry["campaign_checked"], dry
        text = dry["server_sent_set_artifact"]["text"]
        campaign_id = self.campaign("screen", "refine", "confirm", pinned=self.pin(text))
        checked = self.world.post("/validate", {**plan, "campaign_id": campaign_id}).json()
        assert checked["valid"] and checked["server_sent_set_inputs"] == ["candidates"]
        run = self.world.admit(campaign_id=campaign_id)
        assert run.admission["server_sent_set"] == dry["server_sent_set"]
        assert run.admission["server_sent_set_artifact"] == dry["server_sent_set_artifact"]
        return run, text

    def first_level(self):
        """An admitted cascade promoted into its second level, and the bytes for that level."""
        run, text = self.start()
        returned, attempt = self.execute(run.campaign_id, "screen")
        sample = run.sample(returned, attempt)
        assert sample.status_code == 200, sample.text
        done = run.promote(returned, **self.recompute("screen", text, sample.json()))
        assert done.status_code == 201, done.text
        return run, done.json()["promoted_set_artifact"]["text"]


@pytest.fixture
def delivery(world, tmp_path):
    return Delivery(world, tmp_path)


def test_the_first_sent_set_is_known_before_the_campaign(world):
    plan = {"cascade": cascade(), "candidates": candidates()}
    dry = world.post("/validate", plan).json()
    assert (dry["valid"], dry["campaign_id"], dry["server_sent_set_inputs"]) == (True, None, None)
    artifact = dry["server_sent_set_artifact"]
    raw = artifact["text"].encode()
    assert artifact["sha256"] == hashlib.sha256(raw).hexdigest()
    assert artifact["size_bytes"] == len(raw)
    assert deserialize_candidate_set(raw).content_digest == dry["server_sent_set_digest"]
    # Row order does not matter. The admissions still differ in id and nonces.
    first, second = world.admit(), world.admit(candidates=candidates()[::-1])
    for run in (first, second):
        assert run.admission["server_sent_set_digest"] == dry["server_sent_set_digest"]
        assert run.admission["server_sent_set_inputs"] == []  # these campaigns pin no set
    assert first.admission["admission_id"] != second.admission["admission_id"]
    one, two = (run.admission["audit_nonce_commitments"] for run in (first, second))
    assert not set(one.values()) & set(two.values())
    # Another cascade or candidate list is another set.
    renamed = world.post("/validate", {**plan, "cascade": {**cascade(), "cascade_id": "b"}}).json()
    fewer = world.post("/validate", {**plan, "candidates": candidates(9)}).json()
    digests = {item["server_sent_set_digest"] for item in (dry, renamed, fewer)}
    assert len(digests) == 3
    # Without a campaign the cascade is still checked, and so is the caller's scope.
    loop = cascade(rule(), rule("mid", "mid"))
    assert not world.post("/validate", {**plan, "cascade": loop}).json()["valid"]
    world.env.agent(["snapshot:read"], "no-campaigns")
    token = "synthetic-no-campaigns-token-" + "x" * 30
    headers = {"Authorization": f"Bearer {token}", "X-Agent-Destination": "planner.local"}
    refused(world.post("/validate", plan, headers=headers), "forbidden", 403)


def test_an_output_from_before_the_admission_is_not_evidence(world, delivery):
    """The first set can be known early, so results for it can exist early too."""
    early = delivery.start()[0]
    returned, attempt = delivery.execute(early.campaign_id, "screen")
    run, _ = delivery.start()
    assert run.sent.content_digest == early.sent.content_digest
    refused(run.sample(returned, attempt), "stage_attempt_mismatch")


def test_two_levels_run_from_pinned_sets_in_separate_campaigns(world, delivery):
    run, text = delivery.first_level()
    later = delivery.campaign("refine", pinned=delivery.pin(text))
    refined, attempt = delivery.execute(later, "refine")
    sent = deserialize_candidate_set(text)
    sample = run.sample(refined, attempt, sent=sent, to_level="top")
    assert sample.status_code == 200, sample.text
    assert sample.json()["campaign_id"] == run.campaign_id
    assert sample.json()["promoting_campaign_id"] == later
    assert sample.json()["promoting_changed_inputs"] == ["candidates"]
    assert run.sample(refined, attempt, sent=sent, to_level="top").json() == sample.json()

    # The recomputation is compared with the later campaign, not with the first one.
    other = delivery.recompute("refine", text, sample.json(), argv=["python", "-c", "print(2)"])
    body = refused(
        run.promote(refined, sent=sent, to_level="top", **other), "recomputation_method_mismatch"
    )
    assert body["differing_fields"] == ["argv"]
    evidence = delivery.recompute("refine", text, sample.json())
    done = run.promote(refined, sent=sent, to_level="top", **evidence)
    assert done.status_code == 201, done.text
    rules = run.status()["rules"]
    assert [item["state"] for item in rules] == ["promoted", "promoted"]
    assert [item["promoting_campaign_id"] for item in rules] == [run.campaign_id, later]
    answer = world.post(run.path + "/promotions/verify", {"record": done.json()["record"]})
    assert answer.json()["verified"]
    # A campaign that ran a level belongs to that cascade.
    body = {"campaign_id": later, "cascade": cascade(), "candidates": candidates()}
    refused(world.post(body=body), "level_campaign_already_used")


def test_a_later_level_must_pin_the_promoted_set_and_keep_the_method(world, delivery):
    run, text = delivery.first_level()
    sent = deserialize_candidate_set(text)

    def attempt(pinned=None, **changes):
        campaign_id = delivery.campaign("refine", pinned=pinned or delivery.pin(text), **changes)
        return world.attempt(campaign_id, run.returned(sent=sent))

    def sample(attempt_id):
        return run.sample(run.returned(sent=sent), attempt_id, sent=sent, to_level="top")

    first_set = delivery.pin(run.admission["server_sent_set_artifact"]["text"])
    respaced = delivery.pin(json.dumps(json.loads(text), indent=1))
    for pinned in (first_set, respaced):
        refused(sample(attempt(pinned)), "level_input_not_pinned")
    for changes, fields in (
        ({"argv": ["python", "-c", "print(2)"]}, ["argv"]),
        ({"image": "python@sha256:" + "b" * 64}, ["image"]),
        ({"code_input": None}, ["code_input"]),
    ):
        body = refused(sample(attempt(**changes)), "level_method_mismatch")
        assert body["differing_fields"] == fields

    early = attempt()
    world.env.execute(
        "UPDATE campaigns SET created_at='2026-01-01T00:00:00Z' WHERE id="
        "(SELECT campaign_id FROM campaign_stage_attempts WHERE id=?)",
        early,
    )
    refused(sample(early), "level_campaign_before_promotion")
    wrong = delivery.campaign("confirm", pinned=delivery.pin(text))
    refused(sample(world.attempt(wrong, stage="confirm")), "stage_attempt_mismatch")
    # No refusal spent the commitment.
    assert run.status()["rules"][1]["state"] == "committed"
    assert sample(attempt()).status_code == 200


def test_a_later_campaign_serves_one_cascade_only(world, delivery):
    """Even a campaign that pins the promoted sets of two cascades answers for one of them."""
    first, first_text = delivery.first_level()
    second, second_text = delivery.first_level()
    one, two = deserialize_candidate_set(first_text), deserialize_candidate_set(second_text)
    assert one.content_digest != two.content_digest  # the nonce commitments differ

    # The results of one cascade's campaign do not answer the other's set.
    shared = delivery.campaign("refine", pinned=delivery.pin(first_text))
    results, attempt = delivery.execute(shared, "refine")
    refused(second.sample(results, attempt, sent=two, to_level="top"), "candidate_identity_changed")
    assert first.sample(results, attempt, sent=one, to_level="top").status_code == 200
    forged = second.returned(sent=two)
    other = world.attempt(shared, forged, number=2)
    refused(second.sample(forged, other, sent=two, to_level="top"), "level_campaign_already_used")


# --- Verification ---------------------------------------------------------------------


def test_forged_records_do_not_verify(world):
    run = world.admit()
    verify = run.path + "/promotions/verify"
    returned, _, sample = run.sampled()
    record = run.promote(returned, **run.recomputed(sample)).json()["record"]

    def outcome(record):
        answer = world.post(verify, {"record": record})
        assert answer.status_code == 200, answer.text
        assert not answer.json()["verified"]
        return answer.json()["refusals"][0]

    damaged = {**record, "primary_promoted_count": 4}
    assert "record_digest mismatch" in outcome(damaged)["detail"]

    def sealed(**changes):
        """A forgery that agrees with itself."""
        forged = PromotionRecord.model_validate({**record, **changes})
        return {**forged.model_dump(mode="json"), "record_digest": _record_digest(forged)}

    assert outcome(sealed(promoting_attempt_id="someone"))["code"] == "promotion_record_invalid"
    nonce = sha("a nonce the caller chose")
    commitment = commit_audit_nonce(
        nonce, cascade_digest=record["cascade_digest"], from_level="low", to_level="mid"
    )
    forged = sealed(audit_nonce=nonce, audit_nonce_commitment=commitment)
    assert outcome(forged)["code"] == "promotion_record_invalid"
    assert world.post(verify, {"record": record}).json()["verified"]


def test_a_record_for_an_unpromoted_level_is_not_verified(world):
    done = world.admit()
    _, _, promotion = done.promoted()
    fresh = world.admit()
    answer = world.post(fresh.path + "/promotions/verify", {"record": promotion["record"]}).json()
    assert not answer["verified"]
    assert answer["refusals"][0]["code"] == "promotion_not_recorded"
