"""Strict manifests for robot episodes and human videos. They describe recordings by digest and
never carry media, and an action spec describes recorded actions, never commands to send."""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Literal

from pydantic import AfterValidator, Field, model_validator
from tessera_robotics.models import (
    Finite,
    FrozenDict,
    Identifier,
    Sha256,
    StrictModel,
    Text,
    Utf8,
    require_other_source,
    require_unique,
)

Modality = Literal["video", "proprioception", "action", "language", "depth", "tactile"]
# Far beyond any real recording, and small enough that arithmetic on them cannot overflow.
MAX_INT64 = 2**63 - 1
MAX_COUNT = 10**12
TimestampNs = Annotated[int, Field(ge=0, le=MAX_INT64)]
Count = Annotated[int, Field(ge=0, le=MAX_COUNT)]
PositiveCount = Annotated[int, Field(ge=1, le=MAX_COUNT)]
RateHz = Annotated[float, Field(ge=1e-3, le=1e6, allow_inf_nan=False)]
MetadataInt = Annotated[int, Field(ge=-MAX_INT64, le=MAX_INT64)]
Metadata = Annotated[dict[Utf8, Utf8 | bool | MetadataInt | Finite], AfterValidator(FrozenDict)]
ObjectIds = Annotated[tuple[Identifier, ...], Field(strict=False, max_length=1024)]


class _Manifest(StrictModel):
    def canonical_digest(self) -> str:
        """sha256 of the canonical JSON form (sorted keys, compact, ASCII), as core computes it."""
        encoded = json.dumps(
            self.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
        return hashlib.sha256(encoded.encode("ascii")).hexdigest()


class RobotEmbodiment(StrictModel):
    robot_model: Text
    robot_unit_id: Identifier
    end_effector: Text
    dof: Annotated[int, Field(ge=1, le=256)]
    camera_ids: Annotated[tuple[Identifier, ...], Field(strict=False, max_length=64)]
    calibration_digest: Sha256

    @model_validator(mode="after")
    def _distinct_cameras(self) -> RobotEmbodiment:
        require_unique(self.camera_ids, "camera_ids")
        return self


class StreamDescriptor(StrictModel):
    """One recorded stream. ``timestamps_ns`` may hold every frame or a sample of them.

    ``nominal_hz`` may be None only for ``language``, which is an annotation at arbitrary times.
    Timestamp order is not validated here: ``check_episode_sync`` reports it.
    """

    stream_id: Identifier
    modality: Modality
    clock_domain: Identifier
    nominal_hz: RateHz | None
    start_timestamp_ns: TimestampNs
    end_timestamp_ns: TimestampNs
    frame_count: Count
    dropped_frame_count: Count = 0
    timestamps_ns: Annotated[tuple[TimestampNs, ...], Field(strict=False)] | None = None
    sha256: Sha256

    @model_validator(mode="after")
    def _consistent(self) -> StreamDescriptor:
        if self.end_timestamp_ns < self.start_timestamp_ns:
            raise ValueError("end_timestamp_ns must not be before start_timestamp_ns")
        if self.nominal_hz is None and self.modality != "language":
            raise ValueError("nominal_hz is required except for language streams")
        return self


class ActionSpec(StrictModel):
    """How recorded actions are represented."""

    action_space: Literal[
        "joint_position", "joint_velocity", "cartesian_pose", "delta_eef", "gripper_command"
    ]
    units: Text
    control_mode: Text
    normalization_digest: Sha256
    chunk_length: PositiveCount
    execution_offset_steps: Count
    action_dim: PositiveCount


class EpisodeEvent(StrictModel):
    event_type: Literal[
        "reset",
        "intervention_start",
        "intervention_end",
        "recovery",
        "safety_stop",
        "success",
        "progress_step",
    ]
    timestamp_ns: TimestampNs
    actor: Identifier
    progress_fraction: Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)] | None = None
    reason: Text | None = None
    metadata: Metadata = Field(default_factory=FrozenDict)

    @model_validator(mode="after")
    def _progress_has_fraction(self) -> EpisodeEvent:
        if self.event_type == "progress_step" and self.progress_fraction is None:
            raise ValueError("a progress_step event needs progress_fraction")
        return self


class EpisodeManifest(_Manifest):
    """One robot episode. ``source_capture_session_id`` marks a generated scene and names the
    capture session it was generated from, which cannot be the episode's own."""

    episode_id: Identifier
    schema_version: Literal["1"] = "1"
    embodiment: RobotEmbodiment
    site_id: Identifier
    cell_id: Identifier
    task_id: Identifier
    scene_id: Identifier
    object_ids: ObjectIds
    capture_session_id: Identifier
    source_capture_session_id: Identifier | None = None
    operator_or_policy_digest: Sha256
    task_instruction: Text
    streams: Annotated[
        tuple[StreamDescriptor, ...], Field(strict=False, min_length=1, max_length=256)
    ]
    action_spec: ActionSpec
    events: Annotated[tuple[EpisodeEvent, ...], Field(strict=False)] = ()
    duration_ns: Annotated[int, Field(gt=0, le=MAX_INT64)]

    @model_validator(mode="after")
    def _distinct_ids(self) -> EpisodeManifest:
        require_other_source(self.capture_session_id, self.source_capture_session_id)
        require_unique(self.object_ids, "object_ids")
        require_unique(tuple(stream.stream_id for stream in self.streams), "stream ids")
        return self


class HandMotionTrack(StrictModel):
    """Hand motion estimated from video. ``inferred`` has no default: it must be stated."""

    track_id: Identifier
    camera_stream_id: Identifier
    hand: Literal["left", "right"]
    inferred: Literal[True]
    estimator: Text
    sha256: Sha256


class HumanVideoManifest(_Manifest):
    """A video of a person. It never carries robot actions, and any hand motion is an estimate."""

    video_id: Identifier
    schema_version: Literal["1"] = "1"
    task_id: Identifier
    scene_id: Identifier
    object_ids: ObjectIds
    capture_session_id: Identifier
    camera_streams: Annotated[
        tuple[StreamDescriptor, ...], Field(strict=False, min_length=1, max_length=64)
    ]
    language_instructions: Annotated[tuple[Text, ...], Field(strict=False, max_length=256)] = ()
    consent_record_id: Identifier
    license_id: Identifier
    contains_robot_actions: Literal[False] = False
    inferred_hand_motion_labeled: Literal[True] = True
    hand_motion_tracks: (
        Annotated[tuple[HandMotionTrack, ...], Field(strict=False, max_length=256)] | None
    ) = None

    @model_validator(mode="after")
    def _human_video_only(self) -> HumanVideoManifest:
        require_unique(self.object_ids, "object_ids")
        cameras = tuple(stream.stream_id for stream in self.camera_streams)
        require_unique(cameras, "camera stream ids")
        for stream in self.camera_streams:
            if stream.modality not in ("video", "depth"):
                raise ValueError(
                    f"a human video holds camera streams only, not {stream.modality}: it never"
                    " carries robot state or actions"
                )
        tracks = self.hand_motion_tracks or ()
        require_unique(tuple(track.track_id for track in tracks), "hand motion track ids")
        if not {track.camera_stream_id for track in tracks} <= set(cameras):
            raise ValueError("hand motion tracks must name a camera stream of this video")
        return self
