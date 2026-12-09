"""The image a checkpoint is judged by is the image the attempt was placed with.

The runtime capability floor reads the placed stage (the profile its attempt runs on), not the
spec stage; an interrupted attempt's checkpoint event records its grant's pinned image; and a
resume fails closed when the recorded image or the resuming one is unknown or differs.
"""

from __future__ import annotations

import hashlib
import sqlite3
from types import SimpleNamespace

from test_checkpoint_resume_binding import (
    _attempt_entries,
    _bound,
    _rewrite_event,
)
from test_salad_interruption_retry import CHECKPOINT, checkpoint_world, interrupted_with_manifest

from tessera_control import campaign_class_fallback, campaign_placement
from tessera_control.campaign_checkpoint import placed_image, resume_refusal
from tessera_control.campaign_placement import (
    RUNTIME_FLOOR_REASON,
    placed_stage,
    runtime_floor_skip,
)
from tessera_control.campaign_providers import CHECKPOINT_INTERVAL

DIGEST = hashlib.sha256(CHECKPOINT).hexdigest()
OLD = "python@sha256:" + "a" * 64
NEW = "python@sha256:" + "b" * 64


def _stage(provider="salad", every=300, image=OLD):
    return SimpleNamespace(
        provider=provider, inputs=(), checkpoint_every_seconds=every, image=image, key="g1"
    )


class _ByImage:
    """A provider whose declared capabilities depend on the image of the stage it is asked about."""

    def __init__(self, capable_image):
        self.capable_image = capable_image

    def runtime_capabilities(self, stage):
        return (
            frozenset({CHECKPOINT_INTERVAL}) if stage.image == self.capable_image else frozenset()
        )


# -- the floor reads the placed stage ---------------------------------------------------------


def test_a_placed_image_that_declares_the_capability_is_admitted():
    spec = _stage(image=OLD)
    placed = _stage(image=NEW)
    assert runtime_floor_skip(_ByImage(NEW), spec) is not None  # the spec image alone refuses
    assert runtime_floor_skip(_ByImage(NEW), spec, placed=placed) is None


def test_a_placed_image_that_lacks_the_capability_is_refused():
    spec = _stage(image=OLD)
    placed = _stage(image=NEW)
    assert runtime_floor_skip(_ByImage(OLD), spec) is None  # the spec image alone admits
    skip = runtime_floor_skip(_ByImage(OLD), spec, placed=placed)
    assert skip is not None and skip.reason == RUNTIME_FLOOR_REASON
    assert CHECKPOINT_INTERVAL in skip.detail


def test_an_unknown_placed_stage_is_refused_as_unknown():
    skip = runtime_floor_skip(_ByImage(OLD), _stage(image=OLD), placed=None)
    assert skip is not None and skip.reason == RUNTIME_FLOOR_REASON
    assert "unknown" in skip.detail


def test_a_stage_needing_no_capability_ignores_the_placed_stage():
    stage = _stage(every=None)
    assert runtime_floor_skip(_ByImage(NEW), stage, placed=None) is None
    assert runtime_floor_skip(_ByImage(NEW), stage, placed=_stage(image=OLD)) is None


# -- placed_stage -----------------------------------------------------------------------------


def test_a_stage_needing_no_capability_is_placed_as_is_and_nothing_is_read(monkeypatch):
    def boom(*_args):
        raise AssertionError("must not be read")

    monkeypatch.setattr(campaign_class_fallback, "on_current_class", boom)
    stage = _stage(every=None)
    assert placed_stage(object(), object(), stage) is stage


def test_an_unreadable_placement_is_unknown(monkeypatch):
    def boom(*_args):
        raise RuntimeError("cannot read")

    monkeypatch.setattr(campaign_class_fallback, "on_current_class", boom)
    assert placed_stage(object(), object(), _stage()) is None


def test_the_placed_stage_is_what_the_class_fallback_names(monkeypatch):
    other = _stage(image=NEW)
    seen = []

    def current(rt, ctx, key, stage):
        seen.append(key)
        return other

    monkeypatch.setattr(campaign_class_fallback, "on_current_class", current)
    assert campaign_placement.placed_stage(object(), object(), _stage()) is other
    assert seen == ["g1"]


# -- resume_refusal ---------------------------------------------------------------------------


def test_resume_refusal_fails_closed_on_an_unknown_image():
    campaign = {"spec_digest": "sha256:a"}
    assert resume_refusal({"image": None}, campaign, OLD) == "image_unknown"
    assert resume_refusal({"image": OLD}, campaign, None) == "image_unknown"
    assert resume_refusal({"image": None}, campaign, None) == "image_unknown"
    assert resume_refusal({"image": OLD}, campaign, NEW) == "image_changed"
    assert resume_refusal({"image": OLD}, campaign, OLD) is None
    assert resume_refusal({}, campaign, None) is None  # an old event has no image key
    assert resume_refusal({"spec_digest": "sha256:b", "image": None}, campaign, OLD) == (
        "spec_changed"
    )


# -- placed_image -----------------------------------------------------------------------------


def _grants():
    connection = sqlite3.connect(":memory:")
    connection.execute(
        "CREATE TABLE execution_grants(id TEXT PRIMARY KEY, project_id TEXT, pinned_image TEXT)"
    )
    connection.executemany(
        "INSERT INTO execution_grants VALUES (?,?,?)",
        [("g-ok", "p1", OLD), ("g-tag", "p1", "python:3.12")],
    )
    return connection


def test_the_placed_image_is_the_grants_pinned_image_in_the_campaigns_project():
    connection = _grants()
    campaign = {"project_id": "p1"}
    assert placed_image(connection, campaign, {"grant_id": "g-ok"}) == OLD
    assert placed_image(connection, {"project_id": "p2"}, {"grant_id": "g-ok"}) is None
    assert placed_image(connection, campaign, {"grant_id": None}) is None
    assert placed_image(connection, campaign, {}) is None
    assert placed_image(connection, campaign, {"grant_id": "g-missing"}) is None
    assert placed_image(connection, campaign, {"grant_id": "g-tag"}) is None  # not digest-pinned


# -- the recorded event and the resume, end to end --------------------------------------------


def _first_attempt_pinned_image(world):
    rows = world.env.query(
        "SELECT g.pinned_image FROM campaign_stage_attempts a"
        " JOIN execution_grants g ON g.id=a.grant_id WHERE a.attempt=1"
    )
    assert len(rows) == 1
    return rows[0][0]


def _resumed_attempt_two(world):
    world.tick_until(
        lambda: world.attempt()["attempt"] == 2 and world.attempt()["trust_policy_digest"]
    )


def test_the_event_records_the_pinned_image_of_the_interrupted_attempts_grant(tmp_path):
    world = checkpoint_world(tmp_path)
    interrupted_with_manifest(world)
    _resumed_attempt_two(world)
    (event,) = world.events("campaign.interrupted_checkpointed")
    pinned = _first_attempt_pinned_image(world)
    assert pinned and "@sha256:" in pinned
    assert event["image"] == pinned
    assert [i.digest for i in _bound(world)] == [DIGEST]


def test_a_resume_across_a_placed_image_change_refuses(tmp_path):
    world = checkpoint_world(tmp_path)
    interrupted_with_manifest(world)
    _rewrite_event(
        world,
        "campaign.interrupted_checkpointed",
        "json_set(PAYLOAD, '$.image', '" + NEW + "')",
    )
    _resumed_attempt_two(world)
    assert _bound(world) == ()
    assert world.events("campaign.checkpoint_snapshot_composed") == []
    (refused,) = world.events("campaign.checkpoint_resume_refused")
    assert refused["reason"] == "image_changed"
    assert "resumed_from_checkpoint" not in _attempt_entries(world)[2]


def test_a_resume_from_an_event_with_no_known_image_refuses(tmp_path):
    world = checkpoint_world(tmp_path)
    interrupted_with_manifest(world)
    _rewrite_event(
        world,
        "campaign.interrupted_checkpointed",
        "json_set(PAYLOAD, '$.image', json('null'))",
    )
    _resumed_attempt_two(world)
    assert _bound(world) == ()
    (refused,) = world.events("campaign.checkpoint_resume_refused")
    assert refused["reason"] == "image_unknown"
    assert "resumed_from_checkpoint" not in _attempt_entries(world)[2]
