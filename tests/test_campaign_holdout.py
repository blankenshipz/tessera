"""One-time holdout claims of final evaluation stages (ADR 0068).

Synthetic fixtures only: the fake worker writes the scorer's output, and the "labels" are a
small private snapshot staged in a temporary project. No experiment-specific code.
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3

import pytest
from campaign_runner_harness import IMAGE, World, dump
from pydantic import ValidationError

from tessera_control import campaign_provider_worker as worker
from tessera_control import campaign_providers as cp
from tessera_control.agent_campaign_reads import AgentCampaignReads
from tessera_control.campaign_models import parse_spec, spec_digest
from tessera_control.migrations import LATEST_SCHEMA_VERSION
from tessera_control.snapshots import SnapshotStore
from tessera_control.store import Conflict, canonical_digest
from tessera_control.workspace import capture_workspace, inventory_digest

SCOPE = "study-a/final-test"


@pytest.fixture(autouse=True)
def _local_provider():
    yield
    worker.register_from_config(None)


def _world(tmp_path) -> World:
    from provider_trust_fixture import DERIVED, install_trust

    world = World(tmp_path)
    worker_id = world.env.worker["id"]
    cp.configure_providers({"local_docker": {"worker_principal_id": worker_id}})
    install_trust({"local-docker": (DERIVED, [worker_id])})
    return world


def _labels(world: World, content: bytes = b"id,label\n1,0\n") -> tuple[str, str]:
    """A private snapshot standing in for sealed test labels (recorded private_derived)."""
    root = world.tmp / f"labels-{len(content)}"
    root.mkdir()
    (root / "labels.csv").write_bytes(content)
    capture = capture_workspace(root.absolute())
    digest = inventory_digest(capture.inventory)
    _, snapshot = SnapshotStore(world.env.state).adopt_snapshot(
        world.env.owner, world.env.project["id"], f"labels-{len(content)}", digest, capture
    )
    return snapshot["id"], snapshot["digest"]


def _code(env) -> dict:
    return {
        "kind": "snapshot",
        "name": "code",
        "snapshot_id": env.snapshot_id,
        "digest": env.snapshot_digest,
        "data_class": "public",
    }


def _stage(key: str, inputs: list[dict], metric: str, **extra) -> dict:
    return {
        "key": key,
        "provider": "local-docker",
        "runtime": "docker-cpu-v1",
        "image": IMAGE,
        "argv": ["python", "-c", "print(1)"],
        "outputs": [{"name": "result", "path": "data.json", "kind": "metrics", "max_bytes": 1024}],
        "max_duration_seconds": 60,
        "inputs": inputs,
        "metrics": [{"name": metric, "path": "data.json", "json_pointer": "/score"}],
        **extra,
    }


def _spec(
    env, labels: tuple[str, str], *, scope: str = SCOPE, name: str = "eval", code=None
) -> dict:
    snapshot_id, digest = labels
    select = _stage("select", [code or _code(env)], "val_score")
    final = _stage(
        "final",
        [
            {"kind": "stage", "name": "chosen", "stage": "select", "outputs": ["result"]},
            {
                "kind": "snapshot",
                "name": "labels",
                "snapshot_id": snapshot_id,
                "digest": digest,
                "data_class": "private_derived",
            },
        ],
        "test_score",
        evaluation={
            "final": True,
            "holdout": {"input": "labels", "partition_digest": digest, "claim_scope": scope},
        },
    )
    return {
        "version": 2,
        "name": name,
        "budget_cap_cents": 10,
        "deadline_seconds": 3600,
        "stages": [select, final],
    }


def _submit(env, spec: dict, key: str):
    body = {"spec": spec}
    return env.store.submit_campaign(
        env.owner, env.project["id"], key, canonical_digest(body), body
    )


def _claims(world: World) -> list:
    return world.env.query("SELECT * FROM campaign_holdout_claims ORDER BY opened_at")


# -- spec validation (pure) --------------------------------------------------------------

DIGEST = "b" * 64


def _pure(final_extra=None, **evaluation) -> dict:
    labels = {
        "kind": "snapshot",
        "name": "labels",
        "snapshot_id": "snap_labels",
        "digest": DIGEST,
        "data_class": "private_derived",
    }
    code = {
        "kind": "snapshot",
        "name": "code",
        "snapshot_id": "snap_code",
        "digest": "c" * 64,
        "data_class": "public",
    }
    holdout = {"input": "labels", "partition_digest": DIGEST, "claim_scope": SCOPE}
    final = _stage(
        "final",
        [{"kind": "stage", "name": "chosen", "stage": "select", "outputs": ["result"]}, labels],
        "test_score",
        evaluation={"final": True, "holdout": holdout, **evaluation},
        **(final_extra or {}),
    )
    return {
        "version": 2,
        "name": "eval",
        "budget_cap_cents": 10,
        "deadline_seconds": 3600,
        "stages": [_stage("select", [code], "val_score"), final],
    }


def _refused(spec: dict, match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        parse_spec(spec)


def test_a_valid_holdout_spec_parses_and_specs_without_it_keep_their_digest():
    spec = parse_spec(_pure())
    assert spec.stages[1].evaluation.holdout.claim_scope == SCOPE
    plain = _pure()
    del plain["stages"][1]["evaluation"]
    dumped = parse_spec(plain).model_dump(mode="json")
    assert "evaluation" not in dumped["stages"][1]
    assert spec_digest(parse_spec(plain)) != spec_digest(spec)


def test_holdout_shape_refusals():
    _refused(_pure(final=False), "only a stage designated final")
    _refused(
        _pure(holdout={"input": "chosen", "partition_digest": DIGEST, "claim_scope": SCOPE}),
        "must name a snapshot or artifact input",
    )
    _refused(
        _pure(holdout={"input": "labels", "partition_digest": "d" * 64, "claim_scope": SCOPE}),
        "does not match its input's digest",
    )
    _refused(
        _pure({"retry": {"max_attempts": 2, "transient_exit_codes": [7]}}),
        "retry.max_attempts of 1",
    )
    _refused(_pure({"retry": {"max_attempts": 1, "infra_retries": 1}}), "no infra_retries")
    _refused(_pure({"metrics": []}), "must declare the metrics")
    public = _pure()
    public["stages"][1]["inputs"][1]["data_class"] = "public"
    _refused(public, "cannot be declared public")


def test_a_final_stage_feeds_nothing_and_only_it_reads_the_sealed_partition():
    downstream = _pure()
    downstream["stages"].append(
        _stage(
            "after",
            [{"kind": "stage", "name": "score", "stage": "final", "outputs": ["result"]}],
            "x",
        )
    )
    _refused(downstream, "cannot feed another stage")
    peek = _pure()
    peek["stages"][0]["inputs"].append(dict(peek["stages"][1]["inputs"][1]))
    _refused(peek, "is the sealed partition of final")
    twice = _pure()
    second = json.loads(json.dumps(twice["stages"][1]))
    second["key"] = "final2"
    twice["stages"].append(second)
    _refused(twice, "sealed partition")


# -- runner and store -------------------------------------------------------------------


def test_the_final_stage_opens_the_claim_once_and_records_its_scored_metrics(tmp_path):
    world = _world(tmp_path)
    env = world.env
    labels = _labels(world)
    campaign = world.campaign(_spec(env, labels))
    world.tick_all(campaign["id"])
    assert world.status(campaign["id"]) == "succeeded", dump(world, campaign["id"])

    (claim,) = _claims(world)
    assert (claim["partition_digest"], claim["claim_scope"], claim["stage_key"]) == (
        labels[1],
        SCOPE,
        "final",
    )
    assert claim["status"] == "scored"
    assert claim["scored_attempt"] == 1
    assert json.loads(claim["metrics_json"]) == {"test_score": 3.0}
    assert claim["approval_id"] == campaign["approval"]["id"]
    assert claim["spec_digest"] == campaign["spec_digest"]

    # Opened exactly once, after the selection stage succeeded and before the final stage's
    # input was released to the worker.
    (event,) = world.events_of("campaign.holdout_claimed")
    assert event["payload"]["claim_id"] == claim["id"]
    final = world.row(
        "SELECT * FROM campaign_stage_attempts WHERE campaign_id=? AND stage_key='final'",
        campaign["id"],
    )
    released = [
        e
        for e in world.events_of("workspace.snapshot_released")
        if e["payload"]["release_id"] == final["release_id"]
    ]
    assert released and event["cursor"] < released[0]["cursor"]
    assert event["payload"]["attempt"] == 1

    receipt = json.loads(
        world.row("SELECT receipt_json FROM campaign_receipts WHERE campaign_id=?", campaign["id"])[
            "receipt_json"
        ]
    )
    (on_receipt,) = receipt["holdout_claims"]
    assert on_receipt["status"] == "scored"
    assert on_receipt["metrics"] == {"test_score": 3.0}
    stage = next(s for s in receipt["stages"] if s["stage_key"] == "final")
    assert stage["attempts"][0]["measurements"][0]["value"] == 3.0


def test_the_claim_never_opens_before_every_dependency_succeeded(tmp_path):
    from tessera_control import campaign_holdout
    from tessera_control.campaign_models import normalize, parse_spec_json
    from tessera_control.store import _connect

    world = _world(tmp_path)
    env = world.env
    campaign = world.campaign(_spec(env, _labels(world)))
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        row = connection.execute("SELECT * FROM campaigns WHERE id=?", (campaign["id"],)).fetchone()
        stage = normalize(parse_spec_json(row["spec_json"])).stage("final")
        with pytest.raises(RuntimeError, match="before select succeeded"):
            campaign_holdout.open_claim(
                connection, row, campaign["approval"], stage, "2026-01-01T00:00:00Z"
            )
    finally:
        connection.close()
    assert _claims(world) == []


def test_a_repeat_claim_is_refused_at_submit_but_another_scope_is_a_new_claim(tmp_path):
    world = _world(tmp_path)
    env = world.env
    labels = _labels(world)
    campaign = world.campaign(_spec(env, labels))
    world.tick_all(campaign["id"])
    assert world.status(campaign["id"]) == "succeeded", dump(world, campaign["id"])

    with pytest.raises(Conflict, match="already claimed"):
        _submit(env, _spec(env, labels, name="again"), "repeat")
    status, _ = _submit(env, _spec(env, labels, scope="study-a/other", name="other"), "other")
    assert status == 201
    # A non-holdout stage cannot read a partition once it is known to be sealed.
    peek = _spec(env, labels, name="peek")
    peek["stages"] = [
        _stage("peek", [peek["stages"][1]["inputs"][1]], "x"),
    ]
    with pytest.raises(Conflict, match="is a sealed partition"):
        _submit(env, peek, "peek")


def test_two_approved_campaigns_race_and_only_one_opens_the_partition(tmp_path):
    world = _world(tmp_path)
    env = world.env
    labels = _labels(world)
    first = world.campaign(_spec(env, labels, name="first"))
    # Its own code snapshot, so the two selection stages do not share one release.
    other_id, other_digest = _labels(world, b"print('other code')\n")
    code = {
        "kind": "snapshot",
        "name": "code",
        "snapshot_id": other_id,
        "digest": other_digest,
        "data_class": "private_derived",
    }
    second = world.campaign(
        _spec(env, labels, name="second", code=code)
    )  # approved before any claim
    world.tick_all(first["id"])
    world.tick_all(second["id"])
    assert world.status(first["id"]) == "succeeded", dump(world, first["id"])
    assert world.status(second["id"]) == "failed", dump(world, second["id"])

    (claim,) = _claims(world)
    assert claim["campaign_id"] == first["id"]
    refused = world.row(
        "SELECT * FROM campaign_stage_attempts WHERE campaign_id=? AND stage_key='final'",
        second["id"],
    )
    assert refused is not None, dump(world, second["id"])
    assert refused["failure_class"] == "holdout_already_claimed"
    assert refused["release_id"] is None and refused["grant_id"] is None
    stop = world.row("SELECT stop_reason FROM campaigns WHERE id=?", second["id"])["stop_reason"]
    assert stop == "stage_failed:final:holdout_already_claimed"
    assert len(world.events_of("campaign.holdout_claimed")) == 1


def test_a_failed_scorer_spends_the_claim_and_the_partition_stays_sealed(tmp_path):
    world = _world(tmp_path)
    env = world.env
    labels = _labels(world)
    world.scenarios = [
        (0, {"data.json": json.dumps({"score": 1})}),
        (1, {"data.json": json.dumps({"score": 0})}),
    ]
    campaign = world.campaign(_spec(env, labels))
    world.tick_all(campaign["id"])
    assert world.status(campaign["id"]) == "failed", dump(world, campaign["id"])

    (claim,) = _claims(world)
    assert claim["status"] == "spent"
    assert claim["close_reason"] == "stage_failed"
    assert claim["metrics_json"] is None
    receipt = json.loads(
        world.row("SELECT receipt_json FROM campaign_receipts WHERE campaign_id=?", campaign["id"])[
            "receipt_json"
        ]
    )
    assert receipt["holdout_claims"][0]["status"] == "spent"
    with pytest.raises(Conflict, match="already claimed"):
        _submit(env, _spec(env, labels, name="retry"), "retry")
    # The identical spec under a new idempotency key is refused the same way.
    with pytest.raises(Conflict, match="already claimed"):
        _submit(env, _spec(env, labels), "same-spec-new-key")


def test_a_failed_dependency_never_opens_the_claim(tmp_path):
    world = _world(tmp_path)
    env = world.env
    labels = _labels(world)
    world.scenarios = [(1, {"data.json": json.dumps({"score": 0})})]
    campaign = world.campaign(_spec(env, labels))
    world.tick_all(campaign["id"])
    assert world.stages(campaign["id"])["final"] == "skipped", dump(world, campaign["id"])
    assert _claims(world) == []
    status, _ = _submit(env, _spec(env, labels, name="later"), "later")
    assert status == 201


def test_claims_are_permanent_and_readable_through_the_agent_read_path(tmp_path):
    world = _world(tmp_path)
    env = world.env
    labels = _labels(world)
    campaign = world.campaign(_spec(env, labels))
    world.tick_all(campaign["id"])
    assert world.status(campaign["id"]) == "succeeded", dump(world, campaign["id"])

    with sqlite3.connect(env.state / "tessera.sqlite3") as db:
        with pytest.raises(sqlite3.IntegrityError, match="permanent"):
            db.execute("DELETE FROM campaign_holdout_claims")
        with pytest.raises(sqlite3.IntegrityError, match="cannot change"):
            db.execute("UPDATE campaign_holdout_claims SET status='opened'")

    reads = AgentCampaignReads(env.state)
    view = reads.campaign_holdout(env.owner, campaign["id"])
    (stage,) = view["evaluation_stages"]
    assert stage["stage_key"] == "final" and stage["final"] is True
    assert stage["holdout"]["partition_digest"] == labels[1]
    assert stage["claim"]["status"] == "scored"
    assert stage["claim"]["metrics"] == {"test_score": 3.0}
    listed = reads.holdout_claims(env.owner, env.project["id"], labels[1])
    assert [c["campaign_id"] for c in listed["claims"]] == [campaign["id"]]
    assert reads.holdout_claims(env.owner, env.project["id"], "e" * 64)["claims"] == []
    assert env.store.get_campaign(env.owner, campaign["id"])["holdout_claims"][0]["status"] == (
        "scored"
    )


def test_a_campaign_reapproved_after_opening_its_claim_keeps_it(tmp_path):
    world = _world(tmp_path)
    env = world.env
    labels = _labels(world)
    campaign = world.campaign(_spec(env, labels))
    world.tick_until(lambda: bool(_claims(world)))
    # The approver's delegation lapsed mid-run; a person re-approves the same digest.
    env.execute("UPDATE campaigns SET status='paused_delegation_lapsed' WHERE id=?", campaign["id"])
    current = world.row("SELECT revision, spec_digest FROM campaigns WHERE id=?", campaign["id"])
    env.approve({"id": campaign["id"], **dict(current)})
    world.tick_all(campaign["id"])
    assert world.status(campaign["id"]) == "succeeded", dump(world, campaign["id"])
    (claim,) = _claims(world)
    assert claim["status"] == "scored"
    assert len(world.events_of("campaign.holdout_claimed")) == 1


def _final_attempts(world: World, campaign_id: str) -> list:
    return world.env.query(
        "SELECT * FROM campaign_stage_attempts WHERE campaign_id=? AND stage_key='final' "
        "ORDER BY attempt",
        campaign_id,
    )


def test_a_not_started_holdout_attempt_spends_the_claim_and_never_releases_again(
    tmp_path, monkeypatch
):
    """Review finding 1: an ADR 0046 not-started requeue would release the partition again."""
    from test_campaign_autoreconcile import _lapse, _refuse_launches

    world = _world(tmp_path)
    env = world.env
    campaign = world.campaign(_spec(env, _labels(world)))
    cid = campaign["id"]
    world.tick_until(lambda: world.stages(cid)["select"] == "succeeded")
    world.tick_until(
        lambda: any(a["status"] == "admitted" for a in _final_attempts(world, cid)),
        worker=False,
    )
    _refuse_launches(monkeypatch)
    world.poller.run(max_cycles=1)  # the worker leased the grant; Docker refused the launch
    monkeypatch.undo()
    _lapse(world, _final_attempts(world, cid)[0]["grant_id"])
    world.tick_all(cid)

    assert world.status(cid) == "failed", dump(world, cid)
    (only,) = _final_attempts(world, cid)
    assert (only["status"], only["failure_class"]) == ("failed_transient", "not_started")
    stop = world.row("SELECT stop_reason FROM campaigns WHERE id=?", cid)["stop_reason"]
    assert stop == "stage_failed:final:holdout_spent:not_started"
    (claim,) = _claims(world)
    assert claim["status"] == "spent" and claim["metrics_json"] is None
    released = [
        e
        for e in world.events_of("workspace.snapshot_released")
        if e["payload"]["release_id"] == only["release_id"]
    ]
    assert len(released) == 1
    assert len(world.events_of("campaign.holdout_claimed")) == 1


def _output_sha(world: World, campaign_id: str, stage_key: str, name: str = "result") -> str:
    return world.row(
        "SELECT sha256 FROM campaign_stage_io WHERE campaign_id=? AND stage_key=? "
        "AND direction='output' AND name=?",
        campaign_id,
        stage_key,
        name,
    )["sha256"]


def _pause(world: World, campaign_id: str, paused: int) -> None:
    env = world.env
    env.execute(
        """INSERT INTO campaign_steering (campaign_id, org_id, project_id, paused, pause_count,
        updated_at) VALUES (?,?,?,?,1,'2026-01-01T00:00:00Z')
        ON CONFLICT(campaign_id) DO UPDATE SET paused=excluded.paused""",
        campaign_id,
        env.project["org_id"],
        env.project["id"],
        paused,
    )


def test_a_campaign_approved_before_the_claim_is_refused_at_release(tmp_path):
    """Review finding 2: the sealed-input check runs again when the release is created."""
    world = _world(tmp_path)
    env = world.env
    labels = _labels(world)
    peek = _spec(env, labels, name="peek")
    peek["stages"] = [_stage("train", [peek["stages"][1]["inputs"][1]], "x")]
    reader = world.campaign(peek)  # approved while nothing seals the partition yet
    _pause(world, reader["id"], 1)
    holder = world.campaign(_spec(env, labels, name="holder"))
    world.tick_all(holder["id"])
    assert world.status(holder["id"]) == "succeeded", dump(world, holder["id"])
    _pause(world, reader["id"], 0)
    world.tick_all(reader["id"])

    assert world.status(reader["id"]) == "failed", dump(world, reader["id"])
    (attempt,) = world.attempts(reader["id"])
    assert attempt["failure_class"] == "sealed_partition"
    assert attempt["release_id"] is None and attempt["grant_id"] is None
    assert "is a sealed partition" in attempt["failure_detail"]


def test_a_holdout_stage_output_cannot_be_another_campaign_artifact_input(tmp_path):
    """Review finding 3: a held-out score never feeds another campaign."""
    world = _world(tmp_path)
    env = world.env
    holder = world.campaign(_spec(env, _labels(world), name="holder"))
    world.tick_all(holder["id"])
    assert world.status(holder["id"]) == "succeeded", dump(world, holder["id"])

    def consumer(stage_key: str) -> dict:
        source = {
            "kind": "artifact",
            "name": "score",
            "campaign_id": holder["id"],
            "stage": stage_key,
            "output": "result",
            "sha256": _output_sha(world, holder["id"], stage_key),
        }
        return {
            "version": 2,
            "name": "consumer",
            "budget_cap_cents": 10,
            "deadline_seconds": 3600,
            "stages": [_stage("next", [source], "x")],
        }

    with pytest.raises(Conflict, match="output of holdout stage final"):
        _submit(env, consumer("final"), "from-final")
    # The selection stage of the same campaign is an ordinary source.
    status, _ = _submit(env, consumer("select"), "from-select")
    assert status == 201


def test_a_holdout_input_can_be_an_artifact_pinned_by_sha256(tmp_path):
    """Review finding 5: the sealed partition is another campaign's output (an artifact)."""
    world = _world(tmp_path)
    env = world.env
    world.scenarios = [(0, {"data.json": json.dumps({"score": 9})})]
    source = world.campaign(
        {
            "version": 2,
            "name": "labels",
            "budget_cap_cents": 10,
            "deadline_seconds": 3600,
            "stages": [_stage("make", [_code(env)], "rows")],
        }
    )
    world.tick_all(source["id"])
    assert world.status(source["id"]) == "succeeded", dump(world, source["id"])
    sha = _output_sha(world, source["id"], "make")

    spec = _spec(env, ("unused", sha))
    spec["stages"][1]["inputs"][1] = {
        "kind": "artifact",
        "name": "labels",
        "campaign_id": source["id"],
        "stage": "make",
        "output": "result",
        "sha256": sha,
    }
    campaign = world.campaign(spec)
    world.tick_all(campaign["id"])
    assert world.status(campaign["id"]) == "succeeded", dump(world, campaign["id"])
    (claim,) = _claims(world)
    assert (claim["partition_digest"], claim["status"]) == (sha, "scored")
    with pytest.raises(Conflict, match="already claimed"):
        _submit(env, spec, "artifact-repeat")


def test_a_holdout_stage_with_alternate_providers_claims_once(tmp_path):
    """Review finding 5: a holdout stage placed among approved candidates (ADR 0060)."""
    import test_campaign_placement as placement_fixture

    made: list[str] = []

    def providers(provider_id, principal, slots=1):
        placement_fixture._register(provider_id, principal, slots)
        made.append(provider_id)

    try:
        world = placement_fixture._world(tmp_path, providers)
        env = world.env
        spec = _spec(env, _labels(world))
        for stage in spec["stages"]:
            stage["provider"] = placement_fixture.NEAR
        spec["stages"][1]["alternate_providers"] = [
            {"provider": placement_fixture.FAR, "runtime": "docker-cpu-v1"}
        ]
        campaign = world.campaign(spec)
        world.tick_all(campaign["id"])
        assert world.status(campaign["id"]) == "succeeded", dump(world, campaign["id"])
        (claim,) = _claims(world)
        assert claim["status"] == "scored"
        (final,) = _final_attempts(world, campaign["id"])
        assert final["provider_id"] in {placement_fixture.NEAR, placement_fixture.FAR}
        assert len(world.events_of("campaign.holdout_claimed")) == 1
    finally:
        from tessera_control.campaign_providers import unregister_provider

        for provider_id in made:
            unregister_provider(provider_id)


# -- second review (shs2) ----------------------------------------------------------------


def test_an_approved_holdout_declaration_seals_the_partition_before_any_claim(tmp_path):
    """Findings 2/3: sealing starts at the first human approval of a holdout spec."""
    world = _world(tmp_path)
    env = world.env
    labels = _labels(world)
    peek = _spec(env, labels, name="peek")
    peek["stages"] = [_stage("train", [peek["stages"][1]["inputs"][1]], "x")]
    # A submitted but unapproved holdout spec seals nothing (an agent cannot block data).
    submitted = env.submit(spec=_spec(env, labels, name="pending"))
    status, _ = _submit(env, peek, "peek-before")
    assert status == 201
    env.approve(submitted)  # never run: no claim exists
    assert _claims(world) == []
    with pytest.raises(Conflict, match="is a sealed partition"):
        _submit(env, peek, "peek-after")
    # Another holdout stage may still name it as its own holdout input, under a new scope.
    status, _ = _submit(env, _spec(env, labels, scope="study-a/other", name="b"), "other")
    assert status == 201


def test_holdout_stage_outputs_cannot_be_staged_as_an_input_snapshot(tmp_path):
    """Finding 1: the snapshot-staging path is closed for holdout-stage outputs."""
    from tessera_control.dataset_staging import DatasetStagingStore

    world = _world(tmp_path)
    env = world.env
    campaign = world.campaign(_spec(env, _labels(world)))
    world.tick_all(campaign["id"])
    assert world.status(campaign["id"]) == "succeeded", dump(world, campaign["id"])
    staging = DatasetStagingStore(env.state)

    def stage(stage_key: str):
        attempt = world.row(
            "SELECT manifest_id, manifest_digest FROM campaign_stage_attempts "
            "WHERE campaign_id=? AND stage_key=?",
            campaign["id"],
            stage_key,
        )
        payload = {
            "manifest_id": attempt["manifest_id"],
            "expected_manifest_digest": attempt["manifest_digest"],
            "expected_snapshot_digest": "0" * 64,
        }
        return staging.stage(env.human(), env.project["id"], f"stage-{stage_key}", payload)

    with pytest.raises(Conflict, match="holdout stage final"):
        stage("final")
    # The selection stage's outputs reach the ordinary checks (here: a wrong digest).
    with pytest.raises(Conflict) as error:
        stage("select")
    assert "holdout" not in str(error.value)
    assert env.query("SELECT 1 FROM events WHERE event_type='snapshot.staged_from_artifacts'") == []


def test_a_lost_race_at_the_insert_is_a_clean_refusal(tmp_path, monkeypatch):
    """Finding 4: open_claim returns the refusal even if the unique key decides the race."""
    from tessera_control import campaign_holdout
    from tessera_control.campaign_models import normalize, parse_spec_json
    from tessera_control.store import _connect

    world = _world(tmp_path)
    env = world.env
    labels = _labels(world)
    first = world.campaign(_spec(env, labels, name="first"))
    other_id, other_digest = _labels(world, b"print('other code')\n")
    code = {
        "kind": "snapshot",
        "name": "code",
        "snapshot_id": other_id,
        "digest": other_digest,
        "data_class": "private_derived",
    }
    second = world.campaign(_spec(env, labels, name="second", code=code))
    world.tick_all(first["id"])
    assert world.status(first["id"]) == "succeeded", dump(world, first["id"])

    real = campaign_holdout.existing_claim
    calls = []

    def stale(*args):  # the lookup misses the winner once, as an interleaved writer would
        calls.append(args)
        return None if len(calls) == 1 else real(*args)

    monkeypatch.setattr(campaign_holdout, "existing_claim", stale)
    env.execute(
        "UPDATE campaign_stages SET status='succeeded' WHERE campaign_id=? AND stage_key='select'",
        second["id"],
    )
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        row = connection.execute("SELECT * FROM campaigns WHERE id=?", (second["id"],)).fetchone()
        stage = normalize(parse_spec_json(row["spec_json"])).stage("final")
        held, claim = campaign_holdout.open_claim(
            connection, row, second["approval"], stage, "2026-01-01T00:00:00Z"
        )
    finally:
        connection.close()
    assert held is False and claim["campaign_id"] == first["id"]
    assert len(calls) == 2
    (only,) = _claims(world)
    assert only["campaign_id"] == first["id"]


def _other_org(env) -> dict:
    now = "2026-01-01T00:00:00Z"
    env.execute("INSERT OR IGNORE INTO organizations VALUES ('org_two','Two',?)", now)
    env.execute(
        "INSERT OR IGNORE INTO principals (id, org_id, role, token_hash, revoked_at, created_at) "
        "VALUES ('p_two','org_two','human',?,NULL,?)",
        "f" * 64,
        now,
    )
    env.execute(
        "INSERT OR IGNORE INTO credentials "
        "(id, principal_id, kind, audience, project_id, parent_id, "
        "expires_at, revoked_at, created_at, created_by_principal_id) "
        "VALUES ('c_two','p_two','local_owner','control',NULL,NULL,NULL,NULL,?,'p_two')",
        now,
    )
    return {"id": "p_two", "org_id": "org_two", "kind": "local_owner", "automation_label": "t"}


def test_holdout_reads_are_tenant_scoped_and_capped(tmp_path):
    """Findings 5 and 6: another org sees nothing; the per-campaign read reports truncation."""
    from tessera_control.store import NotFound

    world = _world(tmp_path)
    env = world.env
    labels = _labels(world)
    campaign = world.campaign(_spec(env, labels))
    world.tick_all(campaign["id"])
    reads = AgentCampaignReads(env.state)
    stranger = _other_org(env)
    with pytest.raises(NotFound):
        reads.campaign_holdout(stranger, campaign["id"])
    with pytest.raises(NotFound):
        reads.holdout_claims(stranger, env.project["id"])
    with pytest.raises(NotFound):
        reads.holdout_claims(stranger, env.project["id"], labels[1])
    view = reads.campaign_holdout(env.owner, campaign["id"])
    assert view["truncated"] is False and len(view["evaluation_stages"]) == 1


def test_migration_71_to_72_adds_the_claim_table_and_its_triggers(tmp_path):
    """Finding 5: a populated v71 database gains the table and the triggers it would have
    fresh, and the triggers hold after migration."""
    from campaign_fixture import Env

    from tessera_control.migrations import migrate_database
    from tessera_control.store import _connect, validate_database

    env = Env(tmp_path)
    env.submit()  # populated: a campaign row exists
    path = env.state / "tessera.sqlite3"
    query = "SELECT name, sql FROM sqlite_schema WHERE tbl_name='campaign_holdout_claims'"
    fresh = dict(sqlite3.connect(path).execute(query).fetchall())
    assert len(fresh) >= 4  # table, its unique indexes and its triggers
    with sqlite3.connect(path) as db:
        for name, sql in fresh.items():
            # Triggers only: the live-claim index (schema 103) goes with its table.
            if name.startswith("campaign_holdout_claims_") and sql.startswith("CREATE TRIGGER"):
                db.execute(f"DROP TRIGGER {name}")
        db.execute("DROP TABLE campaign_holdout_claims")
        db.execute("UPDATE schema_meta SET schema_version=71")
    assert migrate_database(path, _connect) == LATEST_SCHEMA_VERSION
    assert migrate_database(path, _connect) == LATEST_SCHEMA_VERSION  # a second run is a no-op
    validate_database(path)
    assert dict(sqlite3.connect(path).execute(query).fetchall()) == fresh
    campaign = env.query("SELECT * FROM campaigns")[0]
    approval_id = "approval_x"
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute(
            """INSERT INTO campaign_holdout_claims (id, org_id, project_id, partition_digest,
            claim_scope, campaign_id, stage_key, input_name, approval_id, spec_digest, status,
            opened_at, closed_at) VALUES ('h1',?,?,?,?,?,'final','labels',?,?,'scored',?,?)""",
            (
                campaign["org_id"],
                campaign["project_id"],
                "a" * 64,
                SCOPE,
                campaign["id"],
                approval_id,
                campaign["spec_digest"],
                "2026-01-01T00:00:00Z",
                "2026-01-01T00:00:01Z",
            ),
        )
    with sqlite3.connect(path) as db:
        with pytest.raises(sqlite3.IntegrityError, match="permanent"):
            db.execute("DELETE FROM campaign_holdout_claims")
        with pytest.raises(sqlite3.IntegrityError, match="cannot change"):
            db.execute("UPDATE campaign_holdout_claims SET metrics_json='{}'")


# -- third review follow-ups -------------------------------------------------------------------


def test_sealed_digests_read_only_approved_specs_and_refuse_unreadable_ones(tmp_path):
    from tessera_control import campaign_holdout
    from tessera_control.plan_seals import PlanSealRefused
    from tessera_control.store import _connect

    world = _world(tmp_path)
    env = world.env
    labels = _labels(world)
    project = env.project["id"]

    def sealed() -> set:
        connection = _connect(env.state / "tessera.sqlite3")
        try:
            return campaign_holdout.sealed_digests(connection, project)
        finally:
            connection.close()

    submitted = env.submit(spec=_spec(env, labels, name="pending"))
    assert labels[1] not in sealed()  # submitted, never approved: seals nothing
    env.approve(submitted)
    assert labels[1] in sealed()
    assert labels[1] in sealed()  # served from the per-campaign cache, same answer
    # A stored spec that now declares another digest replaces its cache entry.
    other = _labels(world, b"id,label\n22,1\n")
    env.execute(
        "UPDATE campaigns SET spec_json=? WHERE id=?",
        json.dumps(_spec(env, other, name="pending")),
        submitted["id"],
    )
    assert other[1] in sealed() and labels[1] not in sealed()

    def store(text: str) -> None:
        env.execute("UPDATE campaigns SET spec_json=? WHERE id=?", text, submitted["id"])

    # A stored spec the models no longer parse still seals the digest its JSON names.
    store(json.dumps(_spec(env, labels, name="pending") | {"version": 99}))
    assert labels[1] in sealed() and other[1] not in sealed()
    # When what it seals cannot be read, nothing in the project can be cleared: a holdout with
    # no readable digest, and text that is not JSON. The cached digests are not used instead.
    for text in (
        '{"version": 2, "stages": [{"evaluation": {"holdout": "broken"}}]}',
        '{"version": 2, "stages": [{"evaluation": {"holdout": {"input": "labels"}}}]}',
        '{"holdout": ',
    ):
        store(text)
        with pytest.raises(PlanSealRefused) as refused:
            sealed()
        assert refused.value.code == "plan_seal_unreadable"
    # One that no longer parses but declares no holdout seals nothing, and is not fatal.
    store('{"version": 99, "stages": [{"evaluation": {"final": true, "note": "holdout"}}]}')
    assert not {labels[1], other[1]} & sealed()


def test_the_insert_race_returns_the_stages_own_claim(tmp_path, monkeypatch):
    """open_claim's IntegrityError path when the row that won is this stage's own claim."""
    from tessera_control import campaign_holdout
    from tessera_control.campaign_models import normalize, parse_spec_json
    from tessera_control.store import _connect

    world = _world(tmp_path)
    env = world.env
    campaign = world.campaign(_spec(env, _labels(world)))
    world.tick_all(campaign["id"])
    assert world.status(campaign["id"]) == "succeeded", dump(world, campaign["id"])
    (own,) = _claims(world)

    class _Interleaved:
        """The first own-claim lookup misses, as if the claim were written just after it."""

        def __init__(self, connection):
            self.connection, self.missed = connection, False

        def execute(self, sql, params=()):
            if not self.missed and "FROM campaign_holdout_claims WHERE campaign_id=?" in sql:
                self.missed = True
                return self.connection.execute("SELECT 1 WHERE 0")
            return self.connection.execute(sql, params)

    monkeypatch.setattr(campaign_holdout, "existing_claim", lambda *args: None)
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        row = connection.execute("SELECT * FROM campaigns WHERE id=?", (campaign["id"],)).fetchone()
        stage = normalize(parse_spec_json(row["spec_json"])).stage("final")
        proxy = _Interleaved(connection)
        held, claim = campaign_holdout.open_claim(
            proxy, row, campaign["approval"], stage, "2026-01-01T00:00:00Z"
        )
    finally:
        connection.close()
    assert proxy.missed
    assert held is True and claim["claim_id"] == own["id"]
    assert len(_claims(world)) == 1


def test_the_campaign_holdout_read_reports_truncation_at_the_cap(tmp_path, monkeypatch):
    from tessera_control import agent_campaign_reads

    world = _world(tmp_path)
    env = world.env
    campaign = world.campaign(_spec(env, _labels(world)))
    world.tick_all(campaign["id"])
    monkeypatch.setattr(agent_campaign_reads, "_ROW_CAP", 1)
    view = AgentCampaignReads(env.state).campaign_holdout(env.owner, campaign["id"])
    assert view["truncated"] is True and len(view["evaluation_stages"]) == 1


def test_declared_holdout_cache_is_bounded_and_thread_safe(monkeypatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from tessera_control import campaign_holdout as module

    monkeypatch.setattr(module, "_DECLARED", {})
    monkeypatch.setattr(module, "_DECLARED_LIMIT", 8)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda i: module._declared_holdouts(f"c{i}", "not json"), range(200)))
    assert len(module._DECLARED) <= 8
    assert module._declared_holdouts("c199", "not json") == frozenset()


# -- plan seals (trading gate v2, step E2) ------------------------------------------------


@pytest.fixture
def _synthetic_module():
    from synthetic_module_fixture import synthetic

    from tessera_control.research_modules import register_module, reset_modules

    reset_modules()
    module = synthetic()
    register_module(module)
    yield module
    reset_modules()


def _lock_plan_pinning(world: World, snapshot_id: str, digest: str) -> None:
    """Lock a synthetic plan whose sealed holdout pins ``(snapshot_id, digest)``."""
    from synthetic_module_fixture import insert_locked_synthetic_plan, synthetic

    holdout = dict(synthetic().example_experiment()["sealed_holdout"])
    holdout["snapshot"] = {"snapshot_id": snapshot_id, "digest": digest}
    insert_locked_synthetic_plan(world.env.state / "tessera.sqlite3", sealed_holdout=holdout)


def _reader(env, labels: tuple[str, str], name: str = "peek") -> dict:
    """A campaign (pinned to no module) whose one ordinary stage reads ``labels``."""
    spec = _spec(env, labels, name=name)
    spec["stages"] = [_stage("train", [spec["stages"][1]["inputs"][1]], "x")]
    return spec


def _refused_code(env, spec: dict, key: str, code: str) -> Conflict:
    with pytest.raises(Conflict) as raised:
        _submit(env, spec, key)
    assert getattr(raised.value, "code", None) == code
    assert str(raised.value).startswith(code + ":")
    return raised.value


def test_a_plan_pinned_snapshot_is_sealed_before_any_campaign_declares_it(
    tmp_path, _synthetic_module
):
    world = _world(tmp_path)
    env = world.env
    labels = _labels(world)
    status, _ = _submit(env, _reader(env, labels), "before")
    assert status == 201
    _lock_plan_pinning(world, *labels)
    assert env.query("SELECT 1 FROM campaign_holdout_claims") == []
    _refused_code(env, _reader(env, labels), "after", "plan_sealed_input_refused")
    # A holdout stage naming it passes the input seal but is not the plan's claim (E3).
    _refused_code(env, _spec(env, labels, name="holdout"), "holdout", "holdout_claim_not_planned")


def test_the_same_bytes_under_another_snapshot_id_are_refused(tmp_path, _synthetic_module):
    world = _world(tmp_path)
    env = world.env
    labels = _labels(world)
    _lock_plan_pinning(world, "snap_example_other", labels[1])
    _refused_code(env, _reader(env, labels), "same-bytes", "plan_sealed_input_refused")


def test_the_pinned_id_at_another_digest_is_refused(tmp_path, _synthetic_module):
    world = _world(tmp_path)
    env = world.env
    labels = _labels(world)
    _lock_plan_pinning(world, labels[0], "a" * 64)
    _refused_code(env, _reader(env, labels), "same-id", "plan_sealed_input_refused")


def test_an_artifact_with_the_sealed_digest_is_refused(tmp_path, _synthetic_module):
    world = _world(tmp_path)
    env = world.env
    source = world.campaign(_reader(env, _labels(world), name="source"))
    world.tick_all(source["id"])
    assert world.status(source["id"]) == "succeeded", dump(world, source["id"])
    sha = _output_sha(world, source["id"], "train")
    consumer = {
        "version": 2,
        "name": "consumer",
        "budget_cap_cents": 10,
        "deadline_seconds": 3600,
        "stages": [
            _stage(
                "next",
                [
                    {
                        "kind": "artifact",
                        "name": "copy",
                        "campaign_id": source["id"],
                        "stage": "train",
                        "output": "result",
                        "sha256": sha,
                    }
                ],
                "x",
            )
        ],
    }
    status, _ = _submit(env, consumer, "before")
    assert status == 201
    _lock_plan_pinning(world, "snap_example_other", sha)
    consumer["name"] = "consumer-after"
    _refused_code(env, consumer, "after", "plan_sealed_input_refused")


def _compose_from(world: World, labels: tuple[str, str]) -> tuple[str, str]:
    """A composed snapshot whose one source is ``labels`` (same files, new id and digest)."""
    import hashlib

    from tessera_control.snapshot_composition import SnapshotCompositionStore, composed_inventory

    content = b"id,label\n1,0\n"
    entries = [
        ("src/labels.csv", hashlib.sha256(content).hexdigest(), len(content), "imported_unverified")
    ]
    body = {
        "sources": [
            {
                "name": "src",
                "kind": "snapshot",
                "snapshot_id": labels[0],
                "expected_digest": labels[1],
            }
        ],
        "expected_snapshot_digest": inventory_digest(composed_inventory(entries)),
    }
    env = world.env
    status, composed = SnapshotCompositionStore(env.state).compose(
        env.owner, env.project["id"], "compose-sealed", canonical_digest(body), body
    )
    assert status == 201
    return composed["id"], composed["digest"]


def _adopt(world: World, name: str, files: dict[str, bytes]) -> tuple[str, str]:
    root = world.tmp / name
    root.mkdir()
    for path, content in files.items():
        (root / path).write_bytes(content)
    capture = capture_workspace(root.absolute())
    digest = inventory_digest(capture.inventory)
    _, snapshot = SnapshotStore(world.env.state).adopt_snapshot(
        world.env.owner, world.env.project["id"], name, digest, capture
    )
    return snapshot["id"], snapshot["digest"]


def test_a_composed_snapshot_of_the_sealed_one_is_refused(tmp_path, _synthetic_module):
    world = _world(tmp_path)
    env = world.env
    labels = _labels(world)
    composed = _compose_from(world, labels)
    assert composed[1] != labels[1]
    _lock_plan_pinning(world, *labels)
    _refused_code(env, _reader(env, composed), "composed", "plan_sealed_input_refused")


def test_another_snapshot_holding_a_sealed_file_is_refused(tmp_path, _synthetic_module):
    world = _world(tmp_path)
    env = world.env
    labels = _labels(world)
    rewrapped = _adopt(
        world, "rewrapped", {"labels.csv": b"id,label\n1,0\n", "notes.txt": b"other"}
    )
    unrelated = _adopt(world, "unrelated", {"labels.csv": b"id,label\n2,1\n", "empty.txt": b""})
    empty_only = _adopt(world, "empty-only", {"blank.txt": b""})
    _lock_plan_pinning(world, *labels)
    _refused_code(env, _reader(env, rewrapped), "rewrapped", "plan_sealed_input_refused")
    for key, snapshot in (("unrelated", unrelated), ("empty-only", empty_only)):
        status, _ = _submit(env, _reader(env, snapshot, name=key), key)
        assert status == 201


def test_a_holdout_stage_naming_a_copy_of_the_sealed_snapshot_is_refused(
    tmp_path, _synthetic_module
):
    """A copy named as the holdout input (any scope, no module) is refused, not opened."""
    world = _world(tmp_path)
    env = world.env
    labels = _labels(world)
    composed = _compose_from(world, labels)
    rewrapped = _adopt(
        world, "rewrapped", {"labels.csv": b"id,label\n1,0\n", "notes.txt": b"other"}
    )
    unrelated = _adopt(world, "unrelated", {"labels.csv": b"id,label\n2,1\n"})
    # An ordinary holdout with its own labels that merely shares one non-empty
    # file (under another path) with the sealed snapshot: refused too, fail-closed
    # (documented over-refusal, trading-module-v1.md).
    overlapping = _adopt(
        world,
        "overlapping",
        {"labels.csv": b"id,label\n3,1\n", "shared.csv": b"id,label\n1,0\n"},
    )
    _lock_plan_pinning(world, *labels)
    for key, copy in (
        ("composed", composed),
        ("rewrapped", rewrapped),
        ("overlapping", overlapping),
    ):
        for scope in ("any-scope-1", "any-scope-2"):
            spec = _spec(env, copy, scope=scope, name=f"{key}-{scope}")
            assert _check(world, spec) == "plan_sealed_input_refused"
            _refused_code(env, spec, f"{key}-{scope}", "plan_sealed_input_refused")
    # An ordinary holdout on bytes no plan seals is unaffected (ADR 0068).
    status, _ = _submit(env, _spec(env, unrelated, name="ordinary"), "ordinary")
    assert status == 201


def test_an_artifact_holding_a_sealed_file_is_refused(tmp_path, _synthetic_module):
    import hashlib

    world = _world(tmp_path)
    labels = _labels(world)
    _lock_plan_pinning(world, *labels)
    file_sha = hashlib.sha256(b"id,label\n1,0\n").hexdigest()
    artifact = {
        "kind": "artifact",
        "name": "copy",
        "campaign_id": "campaign_example",
        "stage": "train",
        "output": "result",
        "sha256": file_sha,
    }
    spec = {
        "version": 2,
        "name": "consumer",
        "budget_cap_cents": 10,
        "deadline_seconds": 3600,
        "stages": [_stage("next", [artifact], "x")],
    }
    assert _check(world, spec) == "plan_sealed_input_refused"
    artifact["sha256"] = "c" * 64
    assert _check(world, spec) is None


def test_an_unreadable_sealed_inventory_fails_closed(tmp_path, _synthetic_module):
    from tessera_control.store import _connect

    world = _world(tmp_path)
    labels = _labels(world)
    unrelated = _adopt(world, "unrelated", {"other.csv": b"id,label\n2,1\n"})
    _lock_plan_pinning(world, *labels)
    connection = _connect(world.env.state / "tessera.sqlite3")
    try:
        connection.execute("DROP TRIGGER IF EXISTS source_snapshots_immutable")
        connection.execute(
            "UPDATE source_snapshots SET manifest_json='not json' WHERE id=?", (labels[0],)
        )
        connection.commit()
    finally:
        connection.close()
    _refused_code(world.env, _reader(world.env, unrelated), "unreadable", "plan_seal_unreadable")


def test_a_campaign_pinned_to_no_module_is_refused_too(tmp_path, _synthetic_module):
    """The seal is instance-wide: it does not depend on the campaign's module pin."""
    world = _world(tmp_path)
    env = world.env
    labels = _labels(world)
    spec = _reader(env, labels)
    assert "module_id" not in spec
    _lock_plan_pinning(world, *labels)
    _refused_code(env, spec, "no-module", "plan_sealed_input_refused")


def test_a_plan_sealed_input_is_refused_again_at_release(tmp_path, _synthetic_module):
    world = _world(tmp_path)
    env = world.env
    labels = _labels(world)
    reader = world.campaign(_reader(env, labels))  # approved while no plan seals it
    _pause(world, reader["id"], 1)
    _lock_plan_pinning(world, *labels)
    _pause(world, reader["id"], 0)
    world.tick_all(reader["id"])

    assert world.status(reader["id"]) == "failed", dump(world, reader["id"])
    (attempt,) = world.attempts(reader["id"])
    assert attempt["failure_class"] == "sealed_partition"
    assert attempt["release_id"] is None and attempt["grant_id"] is None
    assert "plan_sealed_input_refused" in attempt["failure_detail"]


def test_the_release_recheck_skips_the_plan_check_when_an_input_is_refused(
    tmp_path, _synthetic_module, monkeypatch
):
    """Rule 5's order: an input refused at the release re-check is reported, and the plan check
    is not consulted, so a plan check that would raise cannot replace the input refusal."""
    from tessera_control import campaign_holdout
    from tessera_control.plan_seals import PlanSealRefused

    world = _world(tmp_path)
    env = world.env
    labels = _labels(world)
    reader = world.campaign(_reader(env, labels))  # approved while no plan seals it
    _pause(world, reader["id"], 1)
    _lock_plan_pinning(world, *labels)
    calls: list[str] = []

    def spy(connection, spec, stage, *args, **kwargs):
        calls.append(stage.key)
        raise PlanSealRefused("plan_seal_unreadable", "probe")

    monkeypatch.setattr(campaign_holdout, "plan_holdout_refusal", spy)
    _pause(world, reader["id"], 0)
    world.tick_all(reader["id"])

    assert world.status(reader["id"]) == "failed", dump(world, reader["id"])
    (attempt,) = world.attempts(reader["id"])
    assert attempt["failure_class"] == "sealed_partition"
    assert attempt["failure_detail"].startswith("plan_sealed_input_refused:")
    assert attempt["release_id"] is None and attempt["grant_id"] is None
    assert calls == []


def test_an_unreadable_seal_refuses_submit_and_release(tmp_path, _synthetic_module, monkeypatch):
    from tessera_control.campaign_holdout import route_data_class_sealed

    world = _world(tmp_path)
    env = world.env
    labels = _labels(world)
    reader = world.campaign(_reader(env, labels))
    _pause(world, reader["id"], 1)
    _lock_plan_pinning(world, "snap_example_other", "a" * 64)

    def broken(extension):
        raise RuntimeError("broken hook")

    monkeypatch.setattr(_synthetic_module, "plan_sealed_inputs", broken)
    other_id, other_digest = _labels(world, b"id,value\n1,20\n")
    _refused_code(
        env, _reader(env, (other_id, other_digest), name="other"), "other", "plan_seal_unreadable"
    )
    _pause(world, reader["id"], 0)
    world.tick_all(reader["id"])
    assert world.status(reader["id"]) == "failed", dump(world, reader["id"])
    (attempt,) = world.attempts(reader["id"])
    assert attempt["failure_class"] == "sealed_partition"
    assert attempt["release_id"] is None
    assert "plan_seal_unreadable" in attempt["failure_detail"]

    from tessera_control.store import _connect

    connection = _connect(env.state / "tessera.sqlite3")
    try:
        assert route_data_class_sealed(connection, env.project["id"], "route_none", None) is True
    finally:
        connection.close()


def test_a_receipt_output_of_a_holdout_stage_cannot_feed_another_campaign(tmp_path):
    """A ``receipt_output`` resolves to a pinned ``artifact`` before the check runs, so the
    holdout-output refusal covers it."""
    world = _world(tmp_path)
    env = world.env
    holder = world.campaign(_spec(env, _labels(world), name="holder"))
    world.tick_all(holder["id"])
    assert world.status(holder["id"]) == "succeeded", dump(world, holder["id"])

    def consumer(stage_key: str) -> dict:
        source = {
            "kind": "receipt_output",
            "name": "score",
            "campaign_id": holder["id"],
            "stage": stage_key,
            "output": "result",
        }
        return {
            "version": 2,
            "name": f"consumer-{stage_key}",
            "budget_cap_cents": 10,
            "deadline_seconds": 3600,
            "stages": [_stage("next", [source], "x")],
        }

    with pytest.raises(Conflict, match="output of holdout stage final"):
        _submit(env, consumer("final"), "from-final")
    status, _ = _submit(env, consumer("select"), "from-select")
    assert status == 201


# -- plan claims (trading gate v2, step E3) -----------------------------------------------

PLANNED_SCOPE = "example/holdout"


@pytest.fixture
def _modules():
    from tessera_control.research_modules import reset_modules

    reset_modules()
    yield
    reset_modules()


def _plan_world(tmp_path, claim_scope: str | None = PLANNED_SCOPE, *, pin=None):
    """A world whose enabled synthetic module's current locked plan pins a private labels
    snapshot (or ``pin``) as its sealed holdout, with ``claim_scope``."""
    from test_research_split_checks import PLAN, _enable_synthetic

    world = _world(tmp_path)
    labels = _labels(world)
    snapshot_id, digest = pin or labels
    holdout = {**PLAN["sealed_holdout"], "snapshot": {"snapshot_id": snapshot_id, "digest": digest}}
    if claim_scope is not None:
        holdout["claim_scope"] = claim_scope
    recorded, _, _ = _enable_synthetic(world.env, sealed_holdout=holdout)
    return world, labels, recorded


def _pinned(env, labels, recorded, *, scope=PLANNED_SCOPE, name="eval", module=None) -> dict:
    spec = _spec(env, labels, scope=scope, name=name)
    spec["module_id"] = module or "tessera.synthetic"
    spec["module_digest"] = recorded.digest
    return spec


def _check(world: World, spec: dict, campaign_id: str | None = None) -> str | None:
    """``check_unclaimed``'s refusal code for ``spec``, or ``None`` when it is admitted."""
    from tessera_control.campaign_holdout import SealedInputRefused, check_unclaimed
    from tessera_control.campaign_models import parse_spec
    from tessera_control.store import _connect

    connection = _connect(world.env.state / "tessera.sqlite3")
    try:
        check_unclaimed(connection, world.env.project["id"], parse_spec(spec), campaign_id)
    except SealedInputRefused as error:
        assert str(error).startswith(error.code + ":")
        return error.code
    finally:
        connection.close()
    return None


def _insert_claim_row(
    world: World,
    campaign_id: str,
    digest: str,
    scope: str,
    status: str,
    *,
    project_id: str | None = None,
    org_id: str = "org_local",
):
    """A closed claim row as the runner leaves it, for a stand-in earlier campaign (written
    straight to the table: only the lookup is under test). ``project_id`` defaults to the
    world's project."""
    from tessera_control.store import _connect

    connection = _connect(world.env.state / "tessera.sqlite3")
    try:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute(
            """INSERT INTO campaign_holdout_claims (id, org_id, project_id, partition_digest,
            claim_scope, campaign_id, stage_key, input_name, approval_id, spec_digest, status,
            opened_at, closed_at, close_reason) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "holdout_claim_" + campaign_id,
                org_id,
                project_id or world.env.project["id"],
                digest,
                scope,
                campaign_id,
                "final",
                "labels",
                "approval_" + campaign_id,
                "d" * 64,
                status,
                "2026-01-01T00:00:00Z",
                "2026-01-01T00:00:01Z",
                "stage_succeeded" if status == "scored" else "stage_failed",
            ),
        )
        connection.commit()
    finally:
        connection.close()


def test_a_plan_without_a_claim_scope_authorises_no_holdout_stage(tmp_path, _modules):
    world, labels, recorded = _plan_world(tmp_path, claim_scope=None)
    for scope in (SCOPE, PLANNED_SCOPE):
        spec = _pinned(world.env, labels, recorded, scope=scope)
        assert _check(world, spec) == "holdout_claim_not_planned"


def test_a_holdout_stage_with_another_claim_scope_is_refused(tmp_path, _modules):
    world, labels, recorded = _plan_world(tmp_path)
    spec = _pinned(world.env, labels, recorded, scope="example/other")
    assert _check(world, spec) == "holdout_claim_not_planned"


def test_a_holdout_stage_in_a_campaign_of_another_module_is_refused(tmp_path, _modules):
    world, labels, recorded = _plan_world(tmp_path)
    # Pinned to no module, and pinned to a module that is not registered.
    assert _check(world, _spec(world.env, labels, scope=PLANNED_SCOPE)) == (
        "holdout_claim_not_planned"
    )
    other = _pinned(world.env, labels, recorded, module="example.other")
    assert _check(world, other) == "holdout_claim_not_planned"
    # Through the API too, with the code on the conflict.
    unpinned = _spec(world.env, labels, scope=PLANNED_SCOPE)
    _refused_code(world.env, unpinned, "unpinned", "holdout_claim_not_planned")


def test_a_holdout_stage_on_another_snapshot_at_the_pinned_id_is_refused(tmp_path, _modules):
    """The plan pins the id at other bytes: the stage names the id, not the plan's pin."""
    world = _world(tmp_path)
    labels = _labels(world)
    from test_research_split_checks import PLAN, _enable_synthetic

    holdout = {
        **PLAN["sealed_holdout"],
        "snapshot": {"snapshot_id": labels[0], "digest": "a" * 64},
        "claim_scope": PLANNED_SCOPE,
    }
    recorded, _, _ = _enable_synthetic(world.env, sealed_holdout=holdout)
    assert _check(world, _pinned(world.env, labels, recorded)) == "holdout_claim_not_planned"


def test_a_holdout_stage_carrying_a_split_lock_is_refused(tmp_path, _modules):
    world, labels, recorded = _plan_world(tmp_path)
    spec = _pinned(world.env, labels, recorded)
    spec["stages"][1]["gate_evidence"] = {
        "split_lock_id": "split_lock_example",
        "seed": 1,
        "metrics": [{"name": "test_score", "partition": "test", "unit": "session"}],
    }
    assert _check(world, spec) == "holdout_stage_is_fold_stage"


def test_the_planned_holdout_stage_is_admitted(tmp_path, _modules):
    world, labels, recorded = _plan_world(tmp_path)
    assert _check(world, _pinned(world.env, labels, recorded)) is None


def test_a_copy_is_refused_where_the_pinned_holdout_stage_is_admitted(tmp_path, _modules):
    world, labels, recorded = _plan_world(tmp_path)
    composed = _compose_from(world, labels)
    assert _check(world, _pinned(world.env, composed, recorded)) == "plan_sealed_input_refused"
    assert _check(world, _pinned(world.env, labels, recorded)) is None


def _relock(world: World, holdout: dict, **changes) -> None:
    """Lock a new synthetic plan version and bind the enabled module to it (a relock)."""
    from synthetic_module_fixture import synthetic, synthetic_plan_content
    from test_research_split_checks import PLAN, _locked

    from tessera_control.research_module_state import validate_module_config
    from tessera_control.research_modules import stamp_registered_config

    kill = [{"metric": "synthetic.net_sharpe", "comparison": "le", "threshold": 0}]
    content = synthetic_plan_content(**{**PLAN, "sealed_holdout": holdout, **changes})
    plan, digest = _locked(
        world.env, "plan", {"kill_conditions": kill, "extensions": {"synthetic": content}}
    )
    config = {"experiment_ref": f"{plan}@{digest}"}
    _, config_digest = validate_module_config(synthetic().config_model(), config)
    stamp_registered_config("tessera.synthetic", config_digest)
    world.env.execute(
        """UPDATE research_module_state SET config_json=?, config_digest=?, revision=revision+1
        WHERE module_id='tessera.synthetic'""",
        json.dumps(config),
        config_digest,
    )


@pytest.mark.parametrize("status", ["scored", "spent"])
def test_a_second_campaign_is_refused_even_with_a_new_scope(tmp_path, _modules, status):
    from test_research_split_checks import PLAN

    world, labels, recorded = _plan_world(tmp_path)
    _insert_claim_row(world, "campaign_first", labels[1], PLANNED_SCOPE, status)
    assert _check(world, _pinned(world.env, labels, recorded)) == "holdout_already_claimed"
    # Relock the plan with another claim scope: the new scope is planned, but opens nothing.
    pin = {"snapshot_id": labels[0], "digest": labels[1]}
    _relock(world, {**PLAN["sealed_holdout"], "snapshot": pin, "claim_scope": "example/second"})
    second = _pinned(world.env, labels, recorded, scope="example/second", name="again")
    assert _check(world, second) == "holdout_already_claimed"
    # Not "not planned": the relocked plan does authorise that scope.
    from tessera_control.campaign_holdout import plan_claim_problem
    from tessera_control.campaign_models import normalize, parse_spec
    from tessera_control.store import _connect

    normal = normalize(parse_spec(second))
    connection = _connect(world.env.state / "tessera.sqlite3")
    try:
        assert plan_claim_problem(connection, normal, normal.stage("final")) is None
    finally:
        connection.close()


def test_an_unscored_plan_authorises_no_claim_even_beside_a_claim_scope(
    tmp_path, _modules, monkeypatch
):
    """A module whose plan model let ``scoring.unscored`` stand beside a claim scope (the
    synthetic model refuses the pair; its readers are stubbed here) still opens nothing: the
    claim check reads the raw marker itself, without the admission checks running."""
    import synthetic_research_module
    from synthetic_module_fixture import synthetic_plan_content
    from test_research_split_checks import PLAN

    from tessera_control.campaign_holdout import plan_claim_problem
    from tessera_control.campaign_models import normalize, parse_spec
    from tessera_control.store import _connect

    world, labels, recorded = _plan_world(tmp_path)
    spec = _pinned(world.env, labels, recorded)
    assert _check(world, spec) is None  # the scored plan authorises this claim
    monkeypatch.setattr(synthetic_research_module, "validate_experiment", lambda e: dict(e))

    def raw_seals(extension: dict) -> list[dict]:
        snapshot = extension["sealed_holdout"]["snapshot"]
        return [{"name": "sealed_holdout", **snapshot}]

    monkeypatch.setattr(synthetic_research_module, "plan_sealed_inputs", raw_seals)
    pin = {"snapshot_id": labels[0], "digest": labels[1]}
    scoring = synthetic_plan_content()["scoring"] | {"unscored": True}
    holdout = {**PLAN["sealed_holdout"], "snapshot": pin, "claim_scope": PLANNED_SCOPE}
    _relock(world, holdout, scoring=scoring)
    assert _check(world, spec) == "holdout_claim_not_planned"
    normal = normalize(parse_spec(spec))
    connection = _connect(world.env.state / "tessera.sqlite3")
    try:
        problem = plan_claim_problem(connection, normal, normal.stage("final"))
    finally:
        connection.close()
    assert problem is not None and problem[0] == "holdout_claim_not_planned"
    assert "unscored" in problem[1]


def test_open_claim_refuses_a_second_scope_inside_the_transaction(tmp_path, _modules):
    from tessera_control import campaign_holdout
    from tessera_control.campaign_models import normalize, parse_spec
    from tessera_control.store import _connect

    world, labels, recorded = _plan_world(tmp_path)
    _insert_claim_row(world, "campaign_first", labels[1], "example/elsewhere", "scored")
    normal = normalize(parse_spec(_pinned(world.env, labels, recorded)))
    stage = normal.stage("final")
    # No upstream stage to wait for: only the claim lookup is under test.
    stage = dataclasses.replace(
        stage, inputs=tuple(item for item in stage.inputs if item.kind != "stage")
    )
    campaign = {
        "id": "campaign_second",
        "org_id": "org_local",
        "project_id": world.env.project["id"],
        "spec_digest": "e" * 64,
    }
    connection = _connect(world.env.state / "tessera.sqlite3")
    try:
        connection.execute("BEGIN IMMEDIATE")
        # The planned spec: an unauthorised stage is refused before any claim lookup.
        held, found = campaign_holdout.open_claim(
            connection,
            campaign,
            {"id": "approval_x"},
            stage,
            "2026-01-02T00:00:00Z",
            spec=normal,
        )
        # Counted inside the transaction: after the rollback an inserted row would be gone.
        inserted = connection.execute(
            "SELECT COUNT(*) FROM campaign_holdout_claims WHERE campaign_id='campaign_second'"
        ).fetchone()[0]
        connection.rollback()
    finally:
        connection.close()
    assert held is False
    assert (found["campaign_id"], found["claim_scope"]) == ("campaign_first", "example/elsewhere")
    assert inserted == 0


def test_open_claim_tags_a_same_project_claim_on_an_unsealed_holdout(tmp_path):
    """No plan seals the holdout, so only the same-project, same-scope lookup runs: the claim
    it returns is tagged with the campaign's project, and the reason names its holder."""
    from tessera_control import campaign_holdout
    from tessera_control.campaign_models import normalize
    from tessera_control.store import _connect

    world = _world(tmp_path)
    labels = _labels(world)
    _insert_claim_row(world, "campaign_first", labels[1], SCOPE, "scored")
    stage = normalize(parse_spec(_spec(world.env, labels))).stage("final")
    # No upstream stage to wait for: only the claim lookup is under test.
    stage = dataclasses.replace(
        stage, inputs=tuple(item for item in stage.inputs if item.kind != "stage")
    )
    project_id = world.env.project["id"]
    campaign = {
        "id": "campaign_second",
        "org_id": "org_local",
        "project_id": project_id,
        "spec_digest": "e" * 64,
    }
    connection = _connect(world.env.state / "tessera.sqlite3")
    try:
        connection.execute("BEGIN IMMEDIATE")
        held, found = campaign_holdout.open_claim(
            connection, campaign, {"id": "approval_x"}, stage, "2026-01-02T00:00:00Z"
        )
        connection.rollback()
    finally:
        connection.close()
    assert held is False
    assert found["campaign_id"] == "campaign_first"
    assert found["project_id"] == project_id
    assert campaign_holdout.claim_holder_reason(found, project_id) == (
        "claimed by campaign campaign_first stage final (scored)"
    )


def test_open_claim_refuses_a_copy_of_a_sealed_snapshot_inside_the_transaction(
    tmp_path, _synthetic_module
):
    """gate-v2 n2: a plan lock committed between the runner's release re-check and the claim
    cannot let a copy that existed before the seal open a claim: ``open_claim`` itself
    refuses the copy in the same transaction as the insert."""
    from tessera_control import campaign_holdout
    from tessera_control.campaign_models import normalize, parse_spec
    from tessera_control.plan_seals import PlanSealRefused
    from tessera_control.store import _connect

    world = _world(tmp_path)
    env = world.env
    labels = _labels(world)
    composed = _compose_from(world, labels)
    # The earlier re-check is bypassed: the stage is normalised before the lock.
    stage = normalize(parse_spec(_spec(env, composed, name="copy-claim"))).stage("final")
    stage = dataclasses.replace(
        stage, inputs=tuple(item for item in stage.inputs if item.kind != "stage")
    )
    _lock_plan_pinning(world, *labels)
    campaign = {
        "id": "campaign_copy",
        "org_id": "org_local",
        "project_id": env.project["id"],
        "spec_digest": "e" * 64,
    }
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        connection.execute("BEGIN IMMEDIATE")
        with pytest.raises(PlanSealRefused) as refused:
            campaign_holdout.open_claim(
                connection, campaign, {"id": "approval_x"}, stage, "2026-01-02T00:00:00Z"
            )
        connection.rollback()
    finally:
        connection.close()
    assert refused.value.code == "plan_sealed_input_refused"
    claims = "SELECT 1 FROM campaign_holdout_claims WHERE campaign_id='campaign_copy'"
    assert env.query(claims) == []


def test_open_claim_refuses_a_copy_before_a_same_project_claim_on_it(tmp_path, _synthetic_module):
    """The documented claim-transaction order: for a holdout stage that is not on a pinned
    snapshot, the copy check runs before the same-project, same-scope claim lookup. So a copy
    of a sealed snapshot that another campaign of this project already claimed is refused
    ``plan_sealed_input_refused``, not handed back as that campaign's claim."""
    from tessera_control import campaign_holdout
    from tessera_control.campaign_models import normalize, parse_spec
    from tessera_control.plan_seals import PlanSealRefused
    from tessera_control.store import _connect

    world = _world(tmp_path)
    env = world.env
    labels = _labels(world)
    composed = _compose_from(world, labels)
    stage = normalize(parse_spec(_spec(env, composed, name="copy-claimed"))).stage("final")
    stage = dataclasses.replace(
        stage, inputs=tuple(item for item in stage.inputs if item.kind != "stage")
    )
    _lock_plan_pinning(world, *labels)
    project_id = env.project["id"]
    _insert_claim_row(world, "campaign_first", composed[1], stage.holdout.claim_scope, "scored")
    campaign = {
        "id": "campaign_copy",
        "org_id": "org_local",
        "project_id": project_id,
        "spec_digest": "e" * 64,
    }
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        connection.execute("BEGIN IMMEDIATE")
        # The same-project claim is there for the lookup to find, had it run first.
        assert (
            campaign_holdout.existing_claim(
                connection, project_id, composed[1], stage.holdout.claim_scope
            )["campaign_id"]
            == "campaign_first"
        )
        with pytest.raises(PlanSealRefused) as refused:
            campaign_holdout.open_claim(
                connection, campaign, {"id": "approval_x"}, stage, "2026-01-02T00:00:00Z"
            )
        connection.rollback()
    finally:
        connection.close()
    assert refused.value.code == "plan_sealed_input_refused"
    claims = "SELECT 1 FROM campaign_holdout_claims WHERE campaign_id='campaign_copy'"
    assert env.query(claims) == []


def test_a_re_approval_of_the_claiming_campaign_is_not_refused_by_its_own_claim(tmp_path, _modules):
    world, labels, recorded = _plan_world(tmp_path)
    _insert_claim_row(world, "campaign_first", labels[1], PLANNED_SCOPE, "scored")
    spec = _pinned(world.env, labels, recorded)
    assert _check(world, spec, "campaign_first") is None
    assert _check(world, spec, "campaign_other") == "holdout_already_claimed"


def _repin(world: World, copy: tuple[str, str]) -> None:
    from test_research_split_checks import PLAN

    pin = {"snapshot_id": copy[0], "digest": copy[1]}
    _relock(world, {**PLAN["sealed_holdout"], "snapshot": pin, "claim_scope": PLANNED_SCOPE})


@pytest.mark.parametrize("kind", ["composed", "adopted"])
def test_re_pinning_a_byte_copy_of_a_claimed_sealed_snapshot_opens_nothing(
    tmp_path, _modules, kind
):
    """The sealed bytes open once overall, not once per pinned digest: a relock pinning a
    copy of an already-claimed sealed snapshot is refused."""
    world, labels, recorded = _plan_world(tmp_path)
    if kind == "composed":
        copy = _compose_from(world, labels)
    else:
        copy = _adopt(world, "rewrapped", {"labels.csv": b"id,label\n1,0\n", "notes.txt": b"x"})
    _insert_claim_row(world, "campaign_first", labels[1], PLANNED_SCOPE, "scored")
    _repin(world, copy)
    # ``check_unclaimed`` is the submit and approval check (an API submit of this strict
    # campaign stops earlier at ``as_of_required``, the documented limit today).
    spec = _pinned(world.env, copy, recorded, name="again")
    assert _check(world, spec) == "holdout_already_claimed"
    assert _check(world, spec, "campaign_first") is None  # the claiming campaign itself


def test_a_claim_on_a_copy_blocks_the_snapshot_pinned_afterwards(tmp_path, _modules):
    """The reverse: a claim recorded on a copy's digest, then the plan pins the original."""
    world, labels, recorded = _plan_world(tmp_path)
    composed = _compose_from(world, labels)
    _insert_claim_row(world, "campaign_first", composed[1], "example/earlier", "spent")
    assert _check(world, _pinned(world.env, labels, recorded)) == "holdout_already_claimed"


def test_the_first_claim_of_a_re_pinned_snapshot_is_still_admitted(tmp_path, _modules):
    """Claims on snapshots sharing no non-empty file never block the pinned pair."""
    world, labels, recorded = _plan_world(tmp_path)
    unrelated = _adopt(world, "unrelated", {"labels.csv": b"id,label\n2,1\n", "empty.txt": b""})
    _insert_claim_row(world, "campaign_first", unrelated[1], PLANNED_SCOPE, "scored")
    copy = _compose_from(world, labels)
    _repin(world, copy)
    assert _check(world, _pinned(world.env, copy, recorded)) is None


def _refusal(world: World, spec: dict):
    """``check_unclaimed``'s ``SealedInputRefused`` for ``spec`` (it must be refused)."""
    from tessera_control.campaign_holdout import SealedInputRefused, check_unclaimed
    from tessera_control.campaign_models import parse_spec
    from tessera_control.store import _connect

    connection = _connect(world.env.state / "tessera.sqlite3")
    try:
        with pytest.raises(SealedInputRefused) as refused:
            check_unclaimed(connection, world.env.project["id"], parse_spec(spec), None)
    finally:
        connection.close()
    return refused.value


def _shared_readme_world(tmp_path, **claim_project):
    """A pinned snapshot with its own labels plus a common README, and an earlier ordinary
    holdout claim on another snapshot sharing only that README."""
    world, _labels, recorded = _plan_world(tmp_path)
    own = _adopt(world, "own", {"labels.csv": b"id,label\n5,5\n", "README": b"common"})
    other = _adopt(world, "other", {"labels.csv": b"id,label\n6,6\n", "README": b"common"})
    _insert_claim_row(
        world, "campaign_first", other[1], "example/ordinary", "scored", **claim_project
    )
    _repin(world, own)
    return world, own, other, recorded


def test_an_ordinary_claim_sharing_only_a_common_file_blocks_the_pinned_holdout(tmp_path, _modules):
    """The other claim need not be on a sealed snapshot: one shared non-empty file (a README)
    is enough. In the same project the reason still names the claiming campaign."""
    world, own, _other, recorded = _shared_readme_world(tmp_path)
    error = _refusal(world, _pinned(world.env, own, recorded))
    assert error.code == "holdout_already_claimed"
    assert "campaign_first" in str(error)


def test_a_claim_in_another_project_is_not_named_in_the_refusal(tmp_path, _modules):
    world, own, other, recorded = _shared_readme_world(
        tmp_path, project_id="project_other", org_id="org_other"
    )
    error = _refusal(world, _pinned(world.env, own, recorded))
    message = str(error)
    assert error.code == "holdout_already_claimed"
    assert message.startswith("holdout_already_claimed:")
    assert "another project" in message
    for leaked in ("campaign_first", "example/ordinary", "scored", other[1][:12]):
        assert leaked not in message


def test_an_exact_digest_claim_in_another_project_is_not_named_in_the_refusal(tmp_path, _modules):
    world, labels, recorded = _plan_world(tmp_path)
    _insert_claim_row(
        world,
        "campaign_first",
        labels[1],
        "example/elsewhere",
        "scored",
        project_id="project_other",
        org_id="org_other",
    )
    error = _refusal(world, _pinned(world.env, labels, recorded))
    message = str(error)
    assert error.code == "holdout_already_claimed"
    assert message.startswith("holdout_already_claimed:")
    assert "another project" in message
    for leaked in ("campaign_first", "example/elsewhere", "scored", labels[1][:12]):
        assert leaked not in message


def test_an_exact_digest_claim_in_the_same_project_is_named(tmp_path, _modules):
    world, labels, recorded = _plan_world(tmp_path)
    _insert_claim_row(world, "campaign_first", labels[1], "example/elsewhere", "scored")
    error = _refusal(world, _pinned(world.env, labels, recorded))
    assert error.code == "holdout_already_claimed"
    assert str(error) == (
        f"holdout_already_claimed: Stage final: plan-sealed partition {labels[1][:12]} was "
        "already claimed (scope 'example/elsewhere') by campaign campaign_first (scored); a "
        "plan-sealed holdout opens once in any scope"
    )


def _plan_refusal_without_project(world: World, spec: dict):
    """``plan_holdout_refusal`` for ``spec``'s final stage with no caller project."""
    from tessera_control.campaign_holdout import plan_holdout_refusal
    from tessera_control.campaign_models import normalize, parse_spec
    from tessera_control.store import _connect

    normal = normalize(parse_spec(spec))
    connection = _connect(world.env.state / "tessera.sqlite3")
    try:
        return plan_holdout_refusal(connection, normal, normal.stage("final"), None)
    finally:
        connection.close()


def test_no_project_reason_does_not_say_another_project(tmp_path, _modules):
    """With no caller project, a claim is never known to be in the same project: the reason
    describes no claim and does not claim it is in another project either."""
    world, own, other, recorded = _shared_readme_world(tmp_path)
    code, reason = _plan_refusal_without_project(world, _pinned(world.env, own, recorded))
    assert code == "holdout_already_claimed"
    assert "another project" not in reason
    assert "another campaign" in reason and "not described" in reason
    for leaked in ("campaign_first", "example/ordinary", "scored", other[1][:12]):
        assert leaked not in reason


def test_no_project_exact_digest_reason_does_not_say_another_project(tmp_path, _modules):
    world, labels, recorded = _plan_world(tmp_path)
    _insert_claim_row(world, "campaign_first", labels[1], "example/elsewhere", "scored")
    code, reason = _plan_refusal_without_project(world, _pinned(world.env, labels, recorded))
    assert code == "holdout_already_claimed"
    assert "another project" not in reason
    assert "another campaign" in reason and "not described" in reason
    for leaked in ("campaign_first", "example/elsewhere", "scored", labels[1][:12]):
        assert leaked not in reason


def _open_direct(world: World, spec: dict, campaign_id: str, *, pass_spec: bool = True):
    """``open_claim`` called directly in ``BEGIN IMMEDIATE`` for ``spec``'s final stage
    (upstream stage inputs stripped), rolled back. Returns ``(result, claims)``: ``result``
    is ``(held, claim)`` or the ``PlanSealRefused`` raised, and ``claims`` is the number of
    claim rows for ``campaign_id`` counted on the open transaction before the rollback."""
    from tessera_control import campaign_holdout
    from tessera_control.campaign_models import normalize, parse_spec
    from tessera_control.plan_seals import PlanSealRefused
    from tessera_control.store import _connect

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
    extra = {"spec": normal} if pass_spec else {}
    connection = _connect(world.env.state / "tessera.sqlite3")
    try:
        connection.execute("PRAGMA foreign_keys=OFF")  # stand-in campaign and approval ids
        connection.execute("BEGIN IMMEDIATE")
        try:
            try:
                result = campaign_holdout.open_claim(
                    connection,
                    campaign,
                    {"id": "approval_x"},
                    stage,
                    "2026-01-02T00:00:00Z",
                    **extra,
                )
            except PlanSealRefused as error:
                result = error
            (claims,) = connection.execute(
                "SELECT COUNT(*) FROM campaign_holdout_claims WHERE campaign_id=?", (campaign_id,)
            ).fetchone()
            return result, claims
        finally:
            connection.rollback()
    finally:
        connection.close()


def test_open_claim_refuses_an_unplanned_holdout_on_a_snapshot_pinned_after_the_recheck(
    tmp_path, _synthetic_module
):
    """gate-v2e n1: an ordinary holdout stage normalised (and re-checked) before a plan lock
    pinning its snapshot cannot open a claim: ``open_claim`` repeats the plan checks."""
    from tessera_control.plan_seals import PlanSealRefused

    world = _world(tmp_path)
    labels = _labels(world)
    spec = _spec(world.env, labels, name="race")
    _lock_plan_pinning(world, *labels)
    result, claims = _open_direct(world, spec, "campaign_race")
    assert isinstance(result, PlanSealRefused)
    assert result.code == "holdout_claim_not_planned"
    assert claims == 0


def test_open_claim_without_a_spec_refuses_a_plan_sealed_holdout(tmp_path, _modules):
    from tessera_control.plan_seals import PlanSealRefused

    world, labels, recorded = _plan_world(tmp_path)
    result, claims = _open_direct(
        world, _pinned(world.env, labels, recorded), "campaign_second", pass_spec=False
    )
    assert isinstance(result, PlanSealRefused)
    assert result.code == "holdout_claim_not_planned"
    assert claims == 0


def test_open_claim_refuses_bytes_claimed_under_another_digest(tmp_path, _modules):
    from tessera_control.plan_seals import PlanSealRefused

    world, labels, recorded = _plan_world(tmp_path)
    copy = _compose_from(world, labels)
    _insert_claim_row(world, "campaign_first", labels[1], PLANNED_SCOPE, "scored")
    _repin(world, copy)
    result, claims = _open_direct(world, _pinned(world.env, copy, recorded), "campaign_second")
    assert isinstance(result, PlanSealRefused)
    assert result.code == "holdout_already_claimed"
    assert claims == 0


def test_open_claim_opens_the_planned_claim(tmp_path, _modules):
    """The authorised planned holdout stage still opens its claim (the only positive test of
    the pinned branch: a strict planned campaign cannot be submitted through the API today)."""
    world, labels, recorded = _plan_world(tmp_path)
    result, claims = _open_direct(world, _pinned(world.env, labels, recorded), "campaign_second")
    assert not isinstance(result, Exception)
    held, claim = result
    assert held is True
    assert claim["claim_scope"] == PLANNED_SCOPE
    assert claim["partition_digest"] == labels[1]
    assert claims == 1


def test_open_claim_fails_closed_on_unreadable_seals(tmp_path, _synthetic_module, monkeypatch):
    from tessera_control.plan_seals import PlanSealRefused

    world = _world(tmp_path)
    labels = _labels(world)
    _lock_plan_pinning(world, "snap_example_other", "a" * 64)

    def broken(extension):
        raise RuntimeError("broken hook")

    monkeypatch.setattr(_synthetic_module, "plan_sealed_inputs", broken)
    result, claims = _open_direct(world, _spec(world.env, labels, name="unreadable"), "campaign_u")
    assert isinstance(result, PlanSealRefused)
    assert result.code == "plan_seal_unreadable"
    assert claims == 0


def test_open_claim_does_not_return_an_unplanned_own_claim_on_a_snapshot_pinned_later(
    tmp_path, _synthetic_module
):
    """gate-v2e f1: an ordinary holdout stage that opened its claim before a plan lock
    pinning its snapshot does not get that claim back on a later tick: the own-claim path
    repeats the plan checks, so the release never reaches an unauthorised campaign."""
    from tessera_control.plan_seals import PlanSealRefused

    world = _world(tmp_path)
    labels = _labels(world)
    spec = _spec(world.env, labels, name="race-own")
    _insert_claim_row(world, "campaign_race", labels[1], "example/ordinary", "scored")
    _lock_plan_pinning(world, *labels)
    result, claims = _open_direct(world, spec, "campaign_race")
    assert isinstance(result, PlanSealRefused)
    assert result.code == "holdout_claim_not_planned"
    assert claims == 1  # the earlier claim stays; nothing new opens


def test_open_claim_returns_the_planned_stage_its_own_claim(tmp_path, _modules):
    """gate-v2e f1: a retry or re-approval of the authorised planned holdout stage still
    gets its own claim back."""
    world, labels, recorded = _plan_world(tmp_path)
    _insert_claim_row(world, "campaign_first", labels[1], PLANNED_SCOPE, "scored")
    result, claims = _open_direct(world, _pinned(world.env, labels, recorded), "campaign_first")
    assert not isinstance(result, Exception)
    held, claim = result
    assert held is True
    assert claim["claim_id"] == "holdout_claim_campaign_first"
    assert claims == 1


@pytest.mark.parametrize(
    ("kind", "code"),
    [("pinned", "holdout_claim_not_planned"), ("copy", "plan_sealed_input_refused")],
)
def test_a_plan_lock_between_the_recheck_and_the_claim_fails_the_attempt_sealed(
    tmp_path, _synthetic_module, monkeypatch, kind, code
):
    """gate-v2e n3: a plan lock landing after the release re-check but before the claim is
    refused by ``open_claim``; the runner maps it to ``sealed_partition``, nothing opens."""
    from tessera_control.campaign_runner import CampaignRunner

    world = _world(tmp_path)
    env = world.env
    labels = _labels(world)
    target = labels if kind == "pinned" else _compose_from(world, labels)
    campaign = world.campaign(_spec(env, target, name=f"race-{kind}"))  # no plan exists yet
    real = CampaignRunner._sealed_input_refused
    rechecks: list[bool] = []  # the release re-check's verdicts on the holdout stage

    def then_lock(self, ctx, spec_stage, attempt):
        refused = real(self, ctx, spec_stage, attempt)  # passes: nothing is sealed yet
        if spec_stage.holdout is not None:
            if not refused and not rechecks:
                _lock_plan_pinning(world, *labels)  # commits before _open_holdout runs
            rechecks.append(refused)
        return refused

    monkeypatch.setattr(CampaignRunner, "_sealed_input_refused", then_lock)
    world.tick_all(campaign["id"])

    # The re-check ran once and passed: the refusal came from open_claim, not a later re-check.
    assert rechecks == [False], dump(world, campaign["id"])
    assert world.status(campaign["id"]) == "failed", dump(world, campaign["id"])
    attempts = world.attempts(campaign["id"])
    assert any(a["stage_key"] == "select" and a["status"] == "succeeded" for a in attempts)
    (final,) = _final_attempts(world, campaign["id"])
    assert final["status"] == "failed_permanent"
    assert final["failure_class"] == "sealed_partition"
    assert final["failure_detail"].startswith(code + ":")
    assert final["release_id"] is None and final["grant_id"] is None
    assert _claims(world) == []
    assert world.events_of("campaign.holdout_claimed") == []


def _runnable(tmp_path, monkeypatch):
    """A campaign whose holdout stage reads ``labels``, approved before any plan exists; then
    a plan pinning ``labels`` is locked. The stage is treated as the plan's claim
    (``plan_claim_problem`` is stubbed: submitting a fully admitted plan-pinned campaign needs
    the whole admission chain, and only the occupancy checks are under test here)."""
    from tessera_control import campaign_holdout

    world = _world(tmp_path)
    labels = _labels(world)
    campaign = world.campaign(_spec(world.env, labels, name="runner"))
    _lock_plan_pinning(world, *labels)
    monkeypatch.setattr(campaign_holdout, "plan_claim_problem", lambda *args: None)
    return world, labels, campaign


def _foreign_claim(world: World, digest: str, scope: str = "example/elsewhere") -> None:
    """An earlier claim on ``digest`` by a campaign in another project."""
    _insert_claim_row(
        world,
        "campaign_first",
        digest,
        scope,
        "scored",
        project_id="project_other",
        org_id="org_other",
    )


def _campaign_record(world: World, campaign_id: str) -> str:
    """Everything the runner wrote about ``campaign_id`` that a caller can read: its attempts'
    failure details, its receipt and its events."""
    details = [a["failure_detail"] or "" for a in world.attempts(campaign_id)]
    receipts = [
        r["receipt_json"]
        for r in world.env.query(
            "SELECT receipt_json FROM campaign_receipts WHERE campaign_id=?", campaign_id
        )
    ]
    events = [
        json.dumps(e, sort_keys=True, default=str) for e in world.env.query("SELECT * FROM events")
    ]
    return "\n".join(details + receipts + events)


def _assert_not_leaked(record: str, detail: str) -> None:
    """The foreign claim's campaign and scope appear nowhere the campaign's caller can read;
    its status and partition prefix are not in the failure detail either (the partition is
    the campaign's own digest, so its own records legitimately carry it)."""
    for leaked in ("campaign_first", "example/elsewhere"):
        assert leaked not in record, leaked
    assert "scored" not in detail


def test_the_runner_recheck_redacts_a_claim_in_another_project(
    tmp_path, _synthetic_module, monkeypatch
):
    """F6: a campaign approved before another project's claim on the plan-sealed digest is
    refused by the release re-check; nothing it records names the foreign claim."""
    world, labels, campaign = _runnable(tmp_path, monkeypatch)  # nothing claimed yet
    _foreign_claim(world, labels[1])
    world.tick_all(campaign["id"])

    assert world.status(campaign["id"]) == "failed", dump(world, campaign["id"])
    (final,) = _final_attempts(world, campaign["id"])
    assert final["failure_class"] == "sealed_partition"
    assert final["failure_detail"].startswith("holdout_already_claimed:")
    assert "another project" in final["failure_detail"]
    assert final["release_id"] is None and final["grant_id"] is None
    assert (
        world.env.query("SELECT 1 FROM campaign_holdout_claims WHERE campaign_id=?", campaign["id"])
        == []
    )
    _assert_not_leaked(_campaign_record(world, campaign["id"]), final["failure_detail"])
    assert labels[1][:12] not in final["failure_detail"]


def _claim_after_the_recheck(world: World, monkeypatch, insert) -> list[bool]:
    """Run ``insert`` right after the holdout stage's release re-check passes, so the claim
    it writes is found by ``open_claim`` inside the claim's transaction."""
    from tessera_control.campaign_runner import CampaignRunner

    real = CampaignRunner._sealed_input_refused
    rechecks: list[bool] = []

    def then_claim(self, ctx, spec_stage, attempt):
        refused = real(self, ctx, spec_stage, attempt)
        if spec_stage.holdout is not None:
            if not refused and not rechecks:
                insert()
            rechecks.append(refused)
        return refused

    monkeypatch.setattr(CampaignRunner, "_sealed_input_refused", then_claim)
    return rechecks


def test_the_runner_message_redacts_a_cross_project_claim_found_inside_the_transaction(
    tmp_path, _synthetic_module, monkeypatch
):
    """F4: open_claim returns another project's claim on the plan-sealed digest; the runner's
    holdout_already_claimed detail does not name it."""
    world, labels, campaign = _runnable(tmp_path, monkeypatch)
    rechecks = _claim_after_the_recheck(
        world, monkeypatch, lambda: _foreign_claim(world, labels[1])
    )
    world.tick_all(campaign["id"])

    assert rechecks == [False], dump(world, campaign["id"])
    assert world.status(campaign["id"]) == "failed", dump(world, campaign["id"])
    (final,) = _final_attempts(world, campaign["id"])
    assert final["status"] == "failed_permanent"
    assert final["failure_class"] == "holdout_already_claimed"
    assert final["failure_detail"] == "claimed in another project"
    assert final["release_id"] is None and final["grant_id"] is None
    assert world.events_of("campaign.holdout_claimed") == []
    _assert_not_leaked(_campaign_record(world, campaign["id"]), final["failure_detail"])
    assert labels[1][:12] not in final["failure_detail"]


@pytest.mark.parametrize("scope", [SCOPE, "example/elsewhere"])
def test_the_runner_message_names_a_same_project_claim(
    tmp_path, _synthetic_module, monkeypatch, scope
):
    """F4: a same-project claim on the plan-sealed partition, written after the release
    re-check, is found inside the transaction by the any-scope lookup (which runs before the
    same-scope one) whether it holds the stage's scope or another; the detail names it. The
    same-scope lookup on an unsealed holdout is pinned by
    ``test_open_claim_tags_a_same_project_claim_on_an_unsealed_holdout``."""
    world, labels, campaign = _runnable(tmp_path, monkeypatch)
    rechecks = _claim_after_the_recheck(
        world,
        monkeypatch,
        lambda: _insert_claim_row(world, "campaign_first", labels[1], scope, "scored"),
    )
    world.tick_all(campaign["id"])

    assert rechecks == [False], dump(world, campaign["id"])
    (final,) = _final_attempts(world, campaign["id"])
    assert final["failure_class"] == "holdout_already_claimed"
    assert final["failure_detail"] == "claimed by campaign campaign_first stage final (scored)"


@pytest.mark.parametrize("path", ["any_scope", "same_project"])
def test_every_occupied_return_of_open_claim_carries_project_id(tmp_path, _modules, path):
    """Both lookups behind ``open_claim``'s ``(False, other)`` tag ``other`` with a
    ``project_id``: the any-scope lookup of a plan-sealed partition with the claim's own
    project, the same-project lookup with the campaign's project."""
    if path == "any_scope":
        world, labels, recorded = _plan_world(tmp_path)
        _foreign_claim(world, labels[1])
        spec = _pinned(world.env, labels, recorded)
        expected = "project_other"
    else:
        world = _world(tmp_path)
        labels = _labels(world)
        _insert_claim_row(world, "campaign_first", labels[1], SCOPE, "scored")
        spec = _spec(world.env, labels)
        expected = world.env.project["id"]
    (held, found), claims = _open_direct(world, spec, "campaign_second")
    assert held is False and claims == 0
    assert found["campaign_id"] == "campaign_first"
    assert found["project_id"] == expected


def test_claim_holder_reason_fails_closed():
    from tessera_control.campaign_holdout import claim_holder_reason

    claim = {"campaign_id": "campaign_first", "stage_key": "final", "status": "scored"}
    named = "claimed by campaign campaign_first stage final (scored)"
    assert claim_holder_reason({**claim, "project_id": "p"}, "p") == named
    assert claim_holder_reason({**claim, "project_id": "q"}, "p") == "claimed in another project"
    # A claim of unknown project, or a caller of unknown project: not described, and not
    # said to be in another project either.
    unknown = claim_holder_reason(claim, "p")
    assert "campaign_first" not in unknown and "another project" not in unknown
    none = claim_holder_reason({**claim, "project_id": "p"}, None)
    assert "campaign_first" not in none and "another project" not in none


@pytest.mark.parametrize(
    ("state", "code"),
    [
        ("unplanned", "holdout_claim_not_planned"),
        ("unreadable", "plan_seal_unreadable"),
        ("planned", "holdout_already_claimed"),
    ],
)
def test_plan_holdout_refusal_and_open_claim_report_the_same_code(
    tmp_path, _modules, monkeypatch, state, code
):
    """One check order (seal state, then authority, then occupancy): the release re-check
    (``plan_holdout_refusal``) and the in-transaction claim (``open_claim``) report the same
    code when a claim is present and an earlier refusal also applies."""
    from tessera_control import campaign_holdout
    from tessera_control.campaign_models import normalize, parse_spec
    from tessera_control.plan_seals import PlanSealRefused
    from tessera_control.store import _connect

    world, labels, recorded = _plan_world(tmp_path)
    if state == "unplanned":
        # The plan declares PLANNED_SCOPE; this stage asks for another scope, which another
        # campaign already holds.
        spec = _pinned(world.env, labels, recorded, scope="example/other")
        _insert_claim_row(world, "campaign_first", labels[1], "example/other", "scored")
    elif state == "unreadable":
        spec = _pinned(world.env, labels, recorded)
        _insert_claim_row(world, "campaign_first", labels[1], PLANNED_SCOPE, "scored")

        def unreadable(connection):
            raise PlanSealRefused("plan_seal_unreadable", "the plan seals cannot be read")

        monkeypatch.setattr(campaign_holdout, "plan_seals", unreadable)
    else:
        spec = _pinned(world.env, labels, recorded)
        _insert_claim_row(world, "campaign_first", labels[1], "example/elsewhere", "scored")

    normal = normalize(parse_spec(spec))
    connection = _connect(world.env.state / "tessera.sqlite3")
    try:
        try:
            refusal = campaign_holdout.plan_holdout_refusal(
                connection,
                normal,
                normal.stage("final"),
                "campaign_second",
                project_id=world.env.project["id"],
            )
            checked = None if refusal is None else refusal[0]
        except PlanSealRefused as error:
            checked = error.code
    finally:
        connection.close()
    assert checked == code

    result, claims = _open_direct(world, spec, "campaign_second")
    if isinstance(result, PlanSealRefused):
        opened = result.code
    else:
        held, found = result
        assert held is False
        assert found["campaign_id"] == "campaign_first"
        opened = "holdout_already_claimed"
    assert opened == code
    assert claims == 0


def test_claim_read_payload_keys_are_unchanged(tmp_path, _modules):
    """The public claim reads carry no ``project_id``: only the reason builders see it."""
    from tessera_control.campaign_holdout import campaign_claims, project_claims, receipt_section
    from tessera_control.store import _connect

    world, labels, _recorded = _plan_world(tmp_path)
    _insert_claim_row(world, "campaign_first", labels[1], PLANNED_SCOPE, "scored")
    connection = _connect(world.env.state / "tessera.sqlite3")
    try:
        reads = [
            *campaign_claims(connection, "campaign_first"),
            *receipt_section(connection, "campaign_first")["holdout_claims"],
            *project_claims(connection, "org_local", world.env.project["id"]),
        ]
    finally:
        connection.close()
    assert len(reads) == 3
    for claim in reads:
        assert "project_id" not in claim
