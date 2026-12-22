"""A holdout claim is spent by a release, not by an attempt that ended before one (ADR 0068).

The claim opens just before the input release. An attempt that ends ``failed_transient`` in
between exposed nothing, so its claim stays open and the stage is requeued; once a release or a
grant existed, the stage fails ``holdout_spent:<class>`` as before. Synthetic fixtures only.
"""

from __future__ import annotations

import shutil

import pytest
from campaign_runner_harness import dump
from test_campaign_holdout import _claims, _final_attempts, _labels, _spec, _world

from tessera_control import campaign_provider_worker as worker
from tessera_control import campaign_runner as cr

INFRA = ("not_started", "synthetic: the provider was unreachable before the release")


@pytest.fixture(autouse=True)
def _local_provider():
    yield
    worker.register_from_config(None)


@pytest.fixture
def world(tmp_path):
    return _world(tmp_path)


def _start(world) -> str:
    return world.campaign(_spec(world.env, _labels(world)))["id"]


def _end_transient(runner, attempt_id: str) -> None:
    """End an attempt as the runner's own infrastructure paths do: transient, settled at 0."""
    with runner.store.runner_connection() as connection:
        runner._touch(
            connection,
            "campaign_stage_attempts",
            "id=?",
            (attempt_id,),
            status="failed_transient",
            failure_class=INFRA[0],
            failure_detail=INFRA[1],
        )
        runner._settle(connection, attempt_id, 0, "unclaimed_zero")


def _lose_infra_before_release(monkeypatch, failures: int) -> None:
    """The final stage's first ``failures`` attempts end after the claim step and before any
    release; later ones wait there, so the state in between can be read."""
    original = cr.CampaignRunner._ensure_release

    def ensure(self, ctx, stage, spec_stage, attempt):
        if spec_stage.holdout is None:
            return original(self, ctx, stage, spec_stage, attempt)
        if attempt["attempt"] > failures:
            raise cr._Waiting
        _end_transient(self, attempt["id"])
        return True

    monkeypatch.setattr(cr.CampaignRunner, "_ensure_release", ensure)


def _hold_at_grant(monkeypatch) -> None:
    original = cr.CampaignRunner._issue_grant

    def issue(self, ctx, stage, spec_stage, attempt):
        if spec_stage.holdout is None:
            return original(self, ctx, stage, spec_stage, attempt)
        raise cr._Waiting

    monkeypatch.setattr(cr.CampaignRunner, "_issue_grant", issue)


def _stop_reason(world, cid: str):
    return world.row("SELECT stop_reason FROM campaigns WHERE id=?", cid)["stop_reason"]


def _final_releases(world, cid: str) -> int:
    """Input releases ever made for the holdout stage, counted from its release steps."""
    return world.row(
        "SELECT COUNT(*) AS n FROM campaign_step_intents WHERE campaign_id=? "
        "AND stage_key='final' AND step='release_snapshot' AND status='done'",
        cid,
    )["n"]


def test_a_pre_release_failure_keeps_the_claim_open_and_the_retry_scores_it(world, monkeypatch):
    """One campaign, read at each point: held after the loss, requeued, then recovered."""
    cid = _start(world)
    _lose_infra_before_release(monkeypatch, failures=1)
    held: list[str] = []
    with pytest.MonkeyPatch.context() as hold:
        # The provider-read hold (ADR 0298) now applies to a holdout stage too.
        hold.setattr(
            cr.CampaignRunner,
            "_provider_wait_holding",
            lambda self, ctx, key: held.append(key) or True,
        )
        world.tick_until(lambda: "final" in held)
        world.runner.tick()
        (first,) = _final_attempts(world, cid)  # neither requeued nor spent
    assert (first["status"], first["failure_class"]) == ("failed_transient", "not_started")
    assert first["release_id"] is None and first["grant_id"] is None
    (opened,) = _claims(world)
    assert (opened["status"], opened["closed_at"]) == ("opened", None)

    world.tick_until(lambda: len(_final_attempts(world, cid)) == 2)
    world.runner.tick()
    assert _final_attempts(world, cid)[1]["status"] == "reserved", dump(world, cid)
    assert world.stages(cid)["final"] not in {"failed", "skipped"}
    assert world.status(cid) == "running" and _stop_reason(world, cid) is None
    assert _claims(world)[0]["status"] == "opened"
    assert _final_releases(world, cid) == 0

    monkeypatch.undo()  # the infrastructure recovers
    world.tick_all(cid)
    assert world.status(cid) == "succeeded", dump(world, cid)
    (scored,) = _claims(world)
    assert (scored["id"], scored["status"]) == (opened["id"], "scored")
    assert scored["scored_attempt"] == 2 and scored["metrics_json"] is not None
    assert len(world.events_of("campaign.holdout_claimed")) == 1
    assert _final_releases(world, cid) == 1  # exposed exactly once, by the attempt that ran


def _assert_spent(world, cid: str, case: str) -> None:
    world.tick_all(cid, worker=False)
    assert world.status(cid) == "failed", (case, dump(world, cid))
    assert _stop_reason(world, cid) == "stage_failed:final:holdout_spent:not_started", case
    (only,) = _final_attempts(world, cid)
    assert only["status"] == "failed_transient", case
    (claim,) = _claims(world)
    assert claim["status"] == "spent" and claim["metrics_json"] is None, case


def test_a_released_or_granted_attempt_still_spends_the_claim(world, monkeypatch):
    """Each evidence of a release alone is enough. The cases start from one released attempt:
    the database is put back between them."""
    cid = _start(world)
    _hold_at_grant(monkeypatch)
    world.tick_until(lambda: any(a["release_id"] for a in _final_attempts(world, cid)))
    (attempt,) = _final_attempts(world, cid)
    assert attempt["grant_id"] is None
    database = world.env.state / "tessera.sqlite3"
    saved = world.tmp / "released.sqlite3"
    shutil.copyfile(database, saved)
    no_release_id = "UPDATE campaign_stage_attempts SET release_id=NULL WHERE id=?"
    no_step = (
        "UPDATE campaign_step_intents SET status='abandoned' WHERE stage_key='final' "
        "AND step='release_snapshot'"
    )

    _end_transient(world.runner, attempt["id"])
    world.env.execute(no_step)
    _assert_spent(world, cid, "release_id")

    # The row shows no release: a crash before it was recorded, or a renewal that cleared it.
    shutil.copyfile(saved, database)
    world.restart_runner()
    world.runner.tick()  # takes the lease
    _end_transient(world.runner, attempt["id"])
    world.env.execute(no_release_id, attempt["id"])
    _assert_spent(world, cid, "completed release step")

    shutil.copyfile(saved, database)
    world.restart_runner()
    monkeypatch.undo()
    world.tick_until(lambda: any(a["grant_id"] for a in _final_attempts(world, cid)), worker=False)
    grant_id = _final_attempts(world, cid)[0]["grant_id"]
    world.env.execute("UPDATE execution_grants SET status='reconciled' WHERE id=?", grant_id)
    _end_transient(world.runner, attempt["id"])
    world.env.execute(no_release_id, attempt["id"])
    world.env.execute(no_step)
    _assert_spent(world, cid, "grant")
