"""Re-measure checks the whole campaign, and a reopened campaign finishes (ADR 0253).

Real stores, runner and a fake worker on temporary state. A re-measure that leaves later
stages pending reopens the campaign; resuming it must run them to a terminal outcome that
receipt readers see. A re-measure refuses (409, nothing written) unless the campaign failed
by exactly this stage's metrics miss. A sealed stage is refused on a real v2 sealed spec.
The last test is the invariant: a verified run whose metrics file is in the manifest never
ends ``metrics_incomplete`` without a successful read of that file.
"""

from __future__ import annotations

import json

import pytest
from campaign_runner_harness import IMAGE, World, dump, stage_spec

from tessera_control import campaign_bookkeeping_hold as bookkeeping
from tessera_control.campaign_bookkeeping_hold import DERIVE_VALUE_MISSING
from tessera_control.campaign_metric_verification import METRICS_INCOMPLETE
from tessera_control.campaign_models import normalize, parse_spec_json
from tessera_control.campaign_provider_worker import register_from_config
from tessera_control.campaign_receipt_read import load_verified_receipt
from tessera_control.campaign_remeasure import (
    COMPLETED_EVENT,
    REMEASURE_EVENT,
    REMEASURED_EVENT,
    _sealed_or_held_out,
)
from tessera_control.experiments import RETAINED_VALUE_MISSING, ExperimentStore
from tessera_control.store import Conflict, StoreError, _connect, canonical_digest

REQUIRED = [{"name": "score", "path": "data.json", "json_pointer": "/score", "required": True}]
TERMINAL = {"succeeded", "stopped", "failed", "cancelled"}


@pytest.fixture(autouse=True)
def _restore_local_docker():
    yield
    register_from_config(None)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _missing_derive(monkeypatch):
    """Stage s1's delegated derive looks like a missing pointer value (the first run's miss).

    The runner's intent key is ``cmp:<campaign>:<stage>:<attempt>:<step>:<ordinal>``."""
    original = ExperimentStore.derive_output_measurement

    def refusing(self, principal, attempt_id, key, *args, **kwargs):
        from tessera_control.campaign_delegation import CAMPAIGN_DELEGATION_KEY

        if CAMPAIGN_DELEGATION_KEY in principal and key.split(":")[2] == "s1":
            raise Conflict(DERIVE_VALUE_MISSING)
        return original(self, principal, attempt_id, key, *args, **kwargs)

    monkeypatch.setattr(ExperimentStore, "derive_output_measurement", refusing)


def _v1(world: World, *, s2_reads_s1: bool = True, extra: list[str] = ()) -> str:
    spec = world.env.spec()
    first = stage_spec(
        world.env, "s1", metrics=REQUIRED, output_paths=["data.json"], max_exposure_cents=4
    )
    stages = [first]
    upstream = {"kind": "stage", "name": "up", "stage": "s1", "paths": ["data.json"]}
    stages.append(
        stage_spec(
            world.env,
            "s2",
            metrics=REQUIRED,
            output_paths=["data.json"],
            max_exposure_cents=4,
            inputs=[first["inputs"][0], upstream] if s2_reads_s1 else None,
        )
    )
    for key in extra:
        stages.append(
            stage_spec(
                world.env,
                key,
                metrics=REQUIRED,
                output_paths=["data.json"],
                max_exposure_cents=4,
                inputs=[first["inputs"][0], {**upstream, "stage": "s2"}],
            )
        )
    spec["budget_cap_cents"] = 4 * len(stages) + 2
    spec["stages"] = stages
    return world.campaign(spec)["id"]


def _settle_incomplete(world: World, cid: str, monkeypatch) -> None:
    with monkeypatch.context() as patch:
        _missing_derive(patch)
        world.tick_all(cid)
    attempt = _attempt(world, cid)
    assert attempt["status"] == "failed_permanent", dump(world, cid)
    assert attempt["failure_class"] == METRICS_INCOMPLETE


def _attempt(world: World, cid: str, key: str = "s1"):
    return world.row(
        """SELECT * FROM campaign_stage_attempts WHERE campaign_id=? AND stage_key=?
        ORDER BY attempt DESC LIMIT 1""",
        cid,
        key,
    )


def _sha(world: World, cid: str, key: str = "s1", path: str = "data.json") -> str:
    manifest = world.row(
        "SELECT artifacts_json FROM artifact_manifests WHERE id=?",
        _attempt(world, cid, key)["manifest_id"],
    )
    items = json.loads(manifest["artifacts_json"])
    return next(item for item in items if item["relative_path"] == path)["sha256"]


def _remeasure(world: World, cid: str, sha: str, key: str = "remeasure-1"):
    body = {
        "stage_key": "s1",
        "attempt": _attempt(world, cid)["attempt"],
        "reason": "metrics file was retained; derive missed it",
        "artifact_sha256": sha,
    }
    return world.env.store.remeasure_campaign(
        world.env.human(), cid, key, canonical_digest(body), body
    )


def _receipt(world: World, cid: str):
    db = _connect(world.env.store.database_path)
    try:
        return load_verified_receipt(db, cid)
    finally:
        db.close()


def _snapshot(world: World, cid: str) -> tuple:
    """Everything a refused re-measure must leave as it was."""
    return (
        world.row(
            "SELECT status, stop_reason, revision, held_cents, settled_cents "
            "FROM campaigns WHERE id=?",
            cid,
        ),
        world.stages(cid),
        [
            (a["stage_key"], a["attempt"], a["status"], a["failure_class"])
            for a in world.attempts(cid)
        ],
        world.env.query("SELECT revision FROM campaign_receipt_revisions WHERE campaign_id=?", cid),
        len(world.events_of(REMEASURE_EVENT)),
        len(world.events_of(REMEASURED_EVENT)),
        len(world.env.query("SELECT 1 FROM research_admitted_attempt_measurements")),
    )


def _refused(world: World, cid: str, sha: str, match: str) -> None:
    before = _snapshot(world, cid)
    with pytest.raises(Conflict, match=match):
        _remeasure(world, cid, sha)
    assert _snapshot(world, cid) == before


# -- 1. a reopened campaign finishes and readers see the final receipt ------------------


def test_remeasure_then_resume_runs_the_next_stage_and_the_final_receipt_wins(
    tmp_path, monkeypatch
):
    world = World(tmp_path)
    cid = _v1(world)
    _settle_incomplete(world, cid, monkeypatch)
    assert world.stages(cid) == {"s1": "failed", "s2": "skipped"}
    original = world.row("SELECT receipt_digest FROM campaign_receipts WHERE campaign_id=?", cid)
    spend_before = world.row("SELECT settled_cents FROM campaigns WHERE id=?", cid)
    status, body = _remeasure(world, cid, _sha(world, cid))
    assert status == 200 and body["corrected"] is True, body
    assert body["campaign_status"] == "running" and body["later_stages_pending"] == ["s2"]
    assert body["receipt_revision"] == 2
    assert _receipt(world, cid).receipt["status"] == "running"
    assert world.row("SELECT settled_cents FROM campaigns WHERE id=?", cid) == spend_before

    revision = world.row("SELECT revision FROM campaigns WHERE id=?", cid)["revision"]
    resume = {"expected_revision": revision, "reason": "owner resumes after re-measure"}
    assert (
        world.env.store.resume_campaign(
            world.env.human(), cid, "resume-1", canonical_digest(resume), resume
        )[0]
        == 200
    )
    world.tick_all(cid)
    assert world.status(cid) == "succeeded", dump(world, cid)
    assert world.stages(cid) == {"s1": "succeeded", "s2": "succeeded"}
    assert _attempt(world, cid, "s2")["status"] == "succeeded"

    # The original receipt row is untouched; the final outcome is the latest revision.
    assert (
        world.row("SELECT receipt_digest FROM campaign_receipts WHERE campaign_id=?", cid)
        == original
    )
    revisions = world.env.query(
        "SELECT revision, supersedes_digest, receipt_digest FROM campaign_receipt_revisions "
        "WHERE campaign_id=? ORDER BY revision",
        cid,
    )
    assert [row["revision"] for row in revisions] == [2, 3]
    assert revisions[0]["supersedes_digest"] == original["receipt_digest"]
    assert revisions[1]["supersedes_digest"] == revisions[0]["receipt_digest"]
    final = _receipt(world, cid)
    assert final.receipt["status"] == "succeeded"
    assert {stage["stage_key"]: stage["status"] for stage in final.receipt["stages"]} == {
        "s1": "succeeded",
        "s2": "succeeded",
    }
    completed = [
        event
        for event in world.events_of(COMPLETED_EVENT)
        if event["payload"]["campaign_id"] == cid
    ]
    assert [event["payload"]["status"] for event in completed] == ["failed", "succeeded"]
    # A further tick does nothing more: the campaign is terminal and stays so.
    world.runner.tick()
    assert world.status(cid) == "succeeded"


def test_a_correction_that_ends_the_campaign_records_its_outcome(tmp_path, monkeypatch):
    world = World(tmp_path)
    cid = _v1(world)
    _settle_incomplete(world, cid, monkeypatch)
    # s2 does not exist as a pending stage here: drop it to make s1 the last stage.
    world.env.execute(
        "UPDATE campaign_stages SET status='succeeded' WHERE campaign_id=? AND stage_key='s2'",
        cid,
    )
    status, body = _remeasure(world, cid, _sha(world, cid))
    assert status == 200 and body["campaign_status"] == "succeeded", body
    outcome = [
        e["payload"]
        for e in world.events_of(REMEASURED_EVENT)
        if e["payload"]["campaign_id"] == cid
    ]
    assert len(outcome) == 1
    assert outcome[0]["corrected"] is True
    assert outcome[0]["attempt_status"] == {"from": "failed_permanent", "to": "succeeded"}
    assert outcome[0]["stage_status"] == {"from": "failed", "to": "succeeded"}
    assert outcome[0]["campaign_status"] == {"from": "failed", "to": "succeeded"}
    assert outcome[0]["receipt_revision"] == 2
    completed = [
        e["payload"] for e in world.events_of(COMPLETED_EVENT) if e["payload"]["campaign_id"] == cid
    ]
    assert completed[-1]["status"] == "succeeded"
    assert completed[-1]["corrected_by"] == "re-measure"
    assert _receipt(world, cid).receipt["status"] == "succeeded"


# -- 2. campaign and other-stage state --------------------------------------------------


def test_remeasure_refuses_a_cancelled_or_stopped_campaign(tmp_path, monkeypatch):
    world = World(tmp_path)
    cid = _v1(world)
    _settle_incomplete(world, cid, monkeypatch)
    sha = _sha(world, cid)
    world.env.execute(
        "UPDATE campaigns SET status='cancelled', stop_reason='cancel:operator' WHERE id=?", cid
    )
    _refused(world, cid, sha, "failed by this stage")
    world.env.execute(
        "UPDATE campaigns SET status='stopped', stop_reason='cancel:operator' WHERE id=?", cid
    )
    _refused(world, cid, sha, "failed by this stage")
    world.env.execute(
        "UPDATE campaigns SET status='failed', stop_reason='stage_failed:s2:os_error:ENOENT' "
        "WHERE id=?",
        cid,
    )
    _refused(world, cid, sha, "failed by this stage")


def test_remeasure_refuses_when_another_stage_failed(tmp_path, monkeypatch):
    world = World(tmp_path)
    cid = _v1(world, s2_reads_s1=False)
    _settle_incomplete(world, cid, monkeypatch)
    world.env.execute(
        "UPDATE campaign_stages SET status='failed' WHERE campaign_id=? AND stage_key='s2'", cid
    )
    _refused(world, cid, _sha(world, cid), "stage s2 is failed")


def test_remeasure_refuses_a_stage_skipped_for_another_cause(tmp_path, monkeypatch):
    world = World(tmp_path)
    cid = _v1(world, s2_reads_s1=False)
    _settle_incomplete(world, cid, monkeypatch)
    sha = _sha(world, cid)
    # An independent stage skipped (a fail-fast skip, not a dead input from s1).
    world.env.execute(
        "UPDATE campaign_stages SET status='skipped' WHERE campaign_id=? AND stage_key='s2'", cid
    )
    _refused(world, cid, sha, "stage s2 is skipped")


def test_remeasure_refuses_a_dependent_stage_that_was_cancelled(tmp_path, monkeypatch):
    world = World(tmp_path)
    cid = _v1(world)
    _settle_incomplete(world, cid, monkeypatch)
    assert world.stages(cid)["s2"] == "skipped"
    campaign = world.row("SELECT org_id, project_id FROM campaigns WHERE id=?", cid)
    world.env.execute(
        """INSERT INTO campaign_stage_cancels (campaign_id, stage_key, org_id, project_id,
        reason, requested_by_principal_id, requested_at) VALUES (?, 's2', ?, ?, 'stop it',
        ?, '2026-01-01T00:00:00Z')""",
        cid,
        campaign["org_id"],
        campaign["project_id"],
        world.env.human()["id"],
    )
    _refused(world, cid, _sha(world, cid), "stage s2 is skipped")


def test_remeasure_refuses_a_dependent_stage_that_already_had_an_attempt(tmp_path, monkeypatch):
    world = World(tmp_path)
    cid = _v1(world)
    _settle_incomplete(world, cid, monkeypatch)
    # Pretend s2 ran and its attempt was cancelled (the runner then skips the stage).
    s1 = _attempt(world, cid)
    columns = [row["name"] for row in world.env.query("PRAGMA table_info(campaign_stage_attempts)")]
    values = dict(s1)
    values.update(
        id=s1["id"] + "-s2",
        stage_key="s2",
        attempt=1,
        status="cancelled",
        failure_class=None,
        grant_id=None,
        manifest_id=None,
        admitted_attempt_id=None,
        release_id=None,
    )
    world.env.execute(
        f"INSERT INTO campaign_stage_attempts ({','.join(columns)}) "
        f"VALUES ({','.join('?' for _ in columns)})",
        *[values.get(name) for name in columns],
    )
    _refused(world, cid, _sha(world, cid), "stage s2 is skipped")


# -- 3. sealed scope on a real v2 spec --------------------------------------------------


def _v2_stage(key: str, inputs: list[dict], **extra) -> dict:
    return {
        "key": key,
        "provider": "local-docker",
        "runtime": "docker-cpu-v1",
        "image": IMAGE,
        "argv": ["python", "-c", "print(1)"],
        "outputs": [{"name": "result", "path": "data.json", "kind": "metrics", "max_bytes": 1024}],
        "metrics": REQUIRED,
        "max_duration_seconds": 60,
        "max_exposure_cents": 4,
        "inputs": inputs,
        **extra,
    }


def _v2_spec(world: World, *, sealed: bool) -> dict:
    env = world.env
    data = {
        "kind": "snapshot",
        "name": "data",
        "snapshot_id": env.snapshot_id,
        "digest": env.snapshot_digest,
        "data_class": "public",
    }
    upstream = {"kind": "stage", "name": "state", "stage": "s1", "outputs": ["result"]}
    roles = {"roles": ["audit"]} if sealed else {}
    spec = {
        "version": 2,
        "name": "re-measure scope",
        "budget_cap_cents": 10,
        "deadline_seconds": 3600,
        "stages": [
            _v2_stage("s1", [data], **roles),
            _v2_stage("s2", [data, upstream], **roles),
        ],
    }
    if sealed:
        spec["seals"] = [{"name": "audit-set", "role": "audit", "digest": env.snapshot_digest}]
    return spec


def test_the_scope_check_reads_real_v2_seal_roles(tmp_path):
    world = World(tmp_path)
    sealed = normalize(parse_spec_json(json.dumps(_v2_spec(world, sealed=True))))
    plain = normalize(parse_spec_json(json.dumps(_v2_spec(world, sealed=False))))
    # A role that is not "evaluation" still mounts sealed data under ADR 0164.
    assert sealed.seals and sealed.stage("s1").roles == ("audit",)
    assert _sealed_or_held_out(sealed.stage("s1"))
    assert _sealed_or_held_out(sealed.stage("s2"))
    # A segment-style training chain (stage input, no roles, no seals) passes.
    assert not _sealed_or_held_out(plain.stage("s1"))
    assert not _sealed_or_held_out(plain.stage("s2"))


def test_remeasure_refuses_a_stage_in_a_real_v2_sealed_scope(tmp_path, monkeypatch):
    world = World(tmp_path)
    register_from_config({"local_docker": {"worker_principal_id": world.env.worker["id"]}})
    cid = world.campaign(_v2_spec(world, sealed=True))["id"]
    _settle_incomplete(world, cid, monkeypatch)
    _refused(world, cid, _sha(world, cid), "sealed or held-out")


def test_remeasure_corrects_a_real_v2_training_chain(tmp_path, monkeypatch):
    world = World(tmp_path)
    register_from_config({"local_docker": {"worker_principal_id": world.env.worker["id"]}})
    cid = world.campaign(_v2_spec(world, sealed=False))["id"]
    _settle_incomplete(world, cid, monkeypatch)
    status, body = _remeasure(world, cid, _sha(world, cid))
    assert status == 200 and body["corrected"] is True, body
    assert body["later_stages_pending"] == ["s2"]
    assert world.stages(cid) == {"s1": "succeeded", "s2": "pending"}


# -- invariant: no metrics_incomplete without a successful read of the retained file ----


def _refuse(error: Exception):
    def install(monkeypatch):
        original = ExperimentStore.derive_output_measurement

        def refusing(self, principal, *args, **kwargs):
            from tessera_control.campaign_delegation import CAMPAIGN_DELEGATION_KEY

            if CAMPAIGN_DELEGATION_KEY in principal:
                raise error
            return original(self, principal, *args, **kwargs)

        monkeypatch.setattr(ExperimentStore, "derive_output_measurement", refusing)

    return install


@pytest.mark.parametrize(
    "case",
    [
        "lock",
        "revision",
        "custody",
        "missing_field",
        "clean",
    ],
)
def test_no_metrics_incomplete_without_a_successful_read_of_the_retained_file(
    tmp_path, monkeypatch, case
):
    """Verified run + metrics file in the manifest never ends ``metrics_incomplete`` unless
    the retained bytes were read and genuinely had no number at the pointer."""
    world = World(tmp_path)
    clock = Clock()
    world.runner.steps.monotonic = clock
    spec = world.env.spec()
    spec["stages"] = [
        stage_spec(
            world.env, "s1", metrics=REQUIRED, output_paths=["data.json"], max_exposure_cents=4
        )
    ]
    cid = world.campaign(spec)["id"]
    reads: list[tuple[str, bool]] = []
    read = ExperimentStore._read_retained_output

    def recording(self, connection, actor, attempt, attempt_id, artifact_id):
        content, digest = read(self, connection, actor, attempt, attempt_id, artifact_id)
        try:
            from tessera_control.experiments import retained_json_number

            retained_json_number(content, "/score")
            reads.append((artifact_id, True))
        except Conflict:
            reads.append((artifact_id, False))
        return content, digest

    monkeypatch.setattr(ExperimentStore, "_read_retained_output", recording)
    if case == "lock":
        _refuse(StoreError("database is locked"))(monkeypatch)
    elif case == "revision":
        _refuse(Conflict("Experiment attempt revision is no longer current."))(monkeypatch)
    elif case == "custody":
        _refuse(Conflict("Output custody integrity check failed."))(monkeypatch)
    elif case == "missing_field":
        world.default_scenario = (0, {"data.json": json.dumps({"other": 1})})

    for _ in range(400):
        world.runner.tick()
        world.poller.run(max_cycles=1)
        if world.status(cid) in TERMINAL:
            break
        if world.events_of(bookkeeping.NEEDS_OPERATOR_EVENT):
            break
        clock.now += bookkeeping.MAX_HELD_BACKOFF_SECONDS + 1
    attempt = _attempt(world, cid)
    assert attempt["manifest_id"] is not None, dump(world, cid)
    manifest = world.row(
        "SELECT artifacts_json FROM artifact_manifests WHERE id=?", attempt["manifest_id"]
    )
    entry = next(
        item
        for item in json.loads(manifest["artifacts_json"])
        if item["relative_path"] == "data.json"
    )
    file_id = entry.get("artifact_id") or entry.get("id")
    if attempt["failure_class"] == METRICS_INCOMPLETE:
        # The invariant: the retained file was read and the value was genuinely absent.
        assert (file_id, False) in reads, (case, reads, dump(world, cid))
        assert not any(ok for _, ok in reads), (case, reads)
    if case == "missing_field":
        assert attempt["failure_class"] == METRICS_INCOMPLETE, dump(world, cid)
    elif case == "clean":
        assert world.status(cid) == "succeeded", dump(world, cid)
    else:
        assert attempt["failure_class"] != METRICS_INCOMPLETE, (case, dump(world, cid))
        assert world.status(cid) not in {"failed", "stopped"}, (case, dump(world, cid))


def test_the_runner_and_experiments_share_the_missing_value_refusal():
    assert DERIVE_VALUE_MISSING == RETAINED_VALUE_MISSING


def test_remeasure_revives_transitive_dependants_only(tmp_path, monkeypatch):
    world = World(tmp_path)
    cid = _v1(world, extra=["s3"])
    _settle_incomplete(world, cid, monkeypatch)
    assert world.stages(cid) == {"s1": "failed", "s2": "skipped", "s3": "skipped"}
    status, body = _remeasure(world, cid, _sha(world, cid))
    assert status == 200 and body["later_stages_pending"] == ["s2", "s3"], body
    assert world.stages(cid) == {"s1": "succeeded", "s2": "pending", "s3": "pending"}
    assert world.status(cid) == "running"
