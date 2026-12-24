"""Group-key inheritance and the holdout leakage check.

A generated scene shows what its source capture shows. If the capture is held out, the scene is
held out too, so a scene must sit in the same split as its capture's group.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from tessera_worldsim import refusal

from .models import Digest, Name, SceneModel, SceneSpec, SourceCaptureLineage


class SourceCapture(SceneModel):
    """A real capture as its dataset records it."""

    capture_id: Name
    digest: Digest
    group_key: Name


def inherit_lineage(capture: SourceCapture) -> SourceCaptureLineage:
    """The lineage every scene generated from ``capture`` must carry."""
    return SourceCaptureLineage(
        source_capture_id=capture.capture_id,
        source_capture_digest=capture.digest,
        group_key=capture.group_key,
    )


@dataclass(frozen=True)
class LeakageProblem:
    code: str
    subject: str
    detail: str


def holdout_leakage_problems(
    scenes: Iterable[SceneSpec],
    captures: Iterable[SourceCapture],
    *,
    scene_splits: Mapping[str, str],
    capture_splits: Mapping[str, str],
) -> list[LeakageProblem]:
    """Every way the split assignment could leak a held-out capture; empty when it cannot.

    ``captures`` is the recorded truth: a scene's own lineage is checked against it, so a scene
    cannot leave a holdout by stating another group. A missing assignment or an unknown capture
    is a problem, not a pass.
    """
    problems: list[LeakageProblem] = []

    def report(code: str, subject: str, detail: str) -> None:
        problems.append(LeakageProblem(code, subject, detail))

    known: dict[str, SourceCapture] = {}
    group_of_digest: dict[str, str] = {}
    splits_of_group: dict[str, set[str]] = {}
    for capture in captures:
        if known.setdefault(capture.capture_id, capture) != capture:
            report("capture_conflict", capture.capture_id, "one capture id has two records")
        if group_of_digest.setdefault(capture.digest, capture.group_key) != capture.group_key:
            report("capture_group_conflict", capture.capture_id, "the same bytes have two groups")
        split = capture_splits.get(capture.capture_id)
        if split is None:
            report("split_unassigned", capture.capture_id, "the capture has no split")
        else:
            splits_of_group.setdefault(capture.group_key, set()).add(split)
    for group, splits in sorted(splits_of_group.items()):
        if len(splits) > 1:
            report("group_split_conflict", group, "the group's captures are in several splits")

    for scene in scenes:
        capture = known.get(scene.lineage.source_capture_id)
        if capture is None:
            report("source_capture_unknown", scene.scene_id, "the source capture is not recorded")
            continue
        if scene.lineage.source_capture_digest != capture.digest:
            report("source_capture_digest_mismatch", scene.scene_id, "the capture digest differs")
        if scene.group_key != capture.group_key:
            report("group_key_not_inherited", scene.scene_id, "the group key is not the capture's")
        split = scene_splits.get(scene.scene_id)
        if split is None:
            report("split_unassigned", scene.scene_id, "the scene has no split")
        elif splits_of_group.get(capture.group_key, {split}) != {split}:
            report("holdout_leakage", scene.scene_id, "the scene is outside its capture's split")
    return problems


def require_no_holdout_leakage(
    scenes: Iterable[SceneSpec],
    captures: Iterable[SourceCapture],
    *,
    scene_splits: Mapping[str, str],
    capture_splits: Mapping[str, str],
) -> None:
    """Raise a ``ValueError`` coded with the first problem, if there is any."""
    problems = holdout_leakage_problems(
        scenes, captures, scene_splits=scene_splits, capture_splits=capture_splits
    )
    if problems:
        first = problems[0]
        raise refusal(first.code, f"{first.subject}: {first.detail} ({len(problems)} problems)")
