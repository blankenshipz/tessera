"""A salvaged checkpoint is resumed only by an attempt that runs the spec and image that wrote it.

The recorded event keeps the campaign spec digest and the stage image; a retry whose spec or
image differs starts clean and says so, and the receipt names which attempt resumed from which
checkpoint. An event recorded before those fields existed keeps resuming as it always did.
"""

from __future__ import annotations

import hashlib

from test_salad_interruption_retry import CHECKPOINT, checkpoint_world, interrupted_with_manifest

from tessera_control.campaign_checkpoint import resume_refusal
from tessera_control.campaign_receipts import build_receipt

DIGEST = hashlib.sha256(CHECKPOINT).hexdigest()


def _two_attempts(world) -> bool:
    return len(world.env.query("SELECT 1 FROM campaign_stage_attempts")) == 2


def _campaign(world) -> dict:
    return dict(world.row("SELECT * FROM campaigns WHERE id=?", world.campaign_id))


def _attempt_entries(world) -> dict[int, dict]:
    with world.runner.store.runner_connection() as connection:
        receipt, _ = build_receipt(connection, _campaign(world), "failed")
    (stage,) = [s for s in receipt["stages"] if s["stage_key"] == "g1"]
    return {a["attempt"]: a for a in stage["attempts"]}


def _rewrite_event(world, event_type, edit) -> None:
    """Edit the event inside the transaction that records it, so the retry never sees the
    original. ``edit`` is an SQL expression over ``payload_json``."""
    world.env.execute(
        f"""CREATE TRIGGER rewrite_checkpoint_event AFTER INSERT ON events
        WHEN NEW.event_type='{event_type}'
        BEGIN UPDATE events SET payload_json={edit.replace("PAYLOAD", "NEW.payload_json")}
        WHERE cursor=NEW.cursor; END"""
    )


def _bound(world):
    ctx = world.runner._load(world.campaign_id)
    return world.runner.bound_inputs(ctx, "g1")


def test_the_event_keeps_the_spec_digest_and_the_image(tmp_path):
    world = checkpoint_world(tmp_path)
    interrupted_with_manifest(world)
    world.tick_until(lambda: _two_attempts(world))
    (event,) = world.events("campaign.interrupted_checkpointed")
    ctx = world.runner._load(world.campaign_id)
    assert event["spec_digest"] == _campaign(world)["spec_digest"]
    assert event["image"] == ctx.spec.stage("g1").image
    assert event["digest"] == DIGEST  # the existing fields stay


def test_a_matching_retry_resumes_and_its_receipt_names_the_checkpoint(tmp_path):
    world = checkpoint_world(tmp_path)
    interrupted_with_manifest(world)
    world.tick_until(
        lambda: world.attempt()["attempt"] == 2 and world.attempt()["trust_policy_digest"]
    )
    assert [i.digest for i in _bound(world)] == [DIGEST]
    (composed,) = world.events("campaign.checkpoint_snapshot_composed")
    assert (composed["from_attempt"], composed["checkpoint_digest"]) == (1, DIGEST)
    entries = _attempt_entries(world)
    assert entries[2]["resumed_from_checkpoint"] == {
        "digest": DIGEST,
        "bytes": len(CHECKPOINT),
        "from_attempt": 1,
    }
    assert "resumed_from_checkpoint" not in entries[1]
    assert world.events("campaign.checkpoint_resume_refused") == []


def test_resume_refusal_codes():
    campaign = {"spec_digest": "sha256:a"}
    assert resume_refusal({}, campaign, "img") is None  # recorded before the fields existed
    assert resume_refusal({"spec_digest": "sha256:a", "image": "img"}, campaign, "img") is None
    assert resume_refusal({"image": "old"}, campaign, "img") == "image_changed"
    assert resume_refusal({"image": "old"}, campaign, None) == "image_unknown"  # fails closed
    assert resume_refusal({"spec_digest": "sha256:b"}, campaign, "img") == "spec_changed"
    both = {"spec_digest": "sha256:b", "image": "old"}
    assert resume_refusal(both, campaign, "img") == "spec_changed"


def test_a_checkpoint_written_under_another_image_is_never_resumed(tmp_path):
    world = checkpoint_world(tmp_path)
    interrupted_with_manifest(world)
    _rewrite_event(
        world,
        "campaign.interrupted_checkpointed",
        "json_set(PAYLOAD, '$.image', 'python@sha256:" + "f" * 64 + "')",
    )
    world.tick_until(
        lambda: world.attempt()["attempt"] == 2 and world.attempt()["trust_policy_digest"]
    )
    assert _bound(world) == ()
    assert world.events("campaign.checkpoint_snapshot_composed") == []
    (refused,) = world.events("campaign.checkpoint_resume_refused")
    assert (refused["reason"], refused["digest"], refused["from_attempt"]) == (
        "image_changed",
        DIGEST,
        1,
    )
    assert (refused["stage_key"], refused["attempt"]) == ("g1", 2)
    world.tick(3)
    assert len(world.events("campaign.checkpoint_resume_refused")) == 1  # once
    assert "resumed_from_checkpoint" not in _attempt_entries(world)[2]


def test_a_checkpoint_written_under_another_spec_is_never_resumed(tmp_path):
    world = checkpoint_world(tmp_path)
    interrupted_with_manifest(world)
    _rewrite_event(
        world,
        "campaign.interrupted_checkpointed",
        "json_set(PAYLOAD, '$.spec_digest', 'sha256:" + "0" * 64 + "')",
    )
    world.tick_until(
        lambda: world.attempt()["attempt"] == 2 and world.attempt()["trust_policy_digest"]
    )
    assert _bound(world) == ()
    (refused,) = world.events("campaign.checkpoint_resume_refused")
    assert refused["reason"] == "spec_changed"


def test_an_event_without_the_new_fields_still_resumes(tmp_path):
    world = checkpoint_world(tmp_path)
    interrupted_with_manifest(world)

    _rewrite_event(
        world,
        "campaign.interrupted_checkpointed",
        "json_remove(PAYLOAD, '$.spec_digest', '$.image')",
    )
    world.tick_until(
        lambda: world.attempt()["attempt"] == 2 and world.attempt()["trust_policy_digest"]
    )
    assert [i.digest for i in _bound(world)] == [DIGEST]
    assert world.events("campaign.checkpoint_resume_refused") == []
    assert _attempt_entries(world)[2]["resumed_from_checkpoint"]["from_attempt"] == 1
