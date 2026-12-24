"""Group keys for ``tessera_robotics.split.check_group_disjointness``."""

from __future__ import annotations

from collections.abc import Iterable

from tessera_robotics.split import GroupKeys

from tessera_robotics_datasets.schema import EpisodeManifest, HumanVideoManifest

Manifest = EpisodeManifest | HumanVideoManifest


def extract_group_keys(manifest: Manifest) -> GroupKeys:
    """The groups a manifest belongs to.

    A generated scene keeps its own capture session and names its source, so
    ``effective_capture_session`` is the source session. A human video has no robot cell.
    """
    episode = manifest if isinstance(manifest, EpisodeManifest) else None
    return GroupKeys(
        item_id=episode.episode_id if episode else manifest.video_id,
        task=manifest.task_id,
        scene=manifest.scene_id,
        object_keys=manifest.object_ids,
        cell=episode.cell_id if episode else None,
        capture_session=manifest.capture_session_id,
        source_capture_session=episode.source_capture_session_id if episode else None,
    )


def build_dataset_group_index(manifests: Iterable[Manifest]) -> dict[str, GroupKeys]:
    """Group keys by item id for one split, ready to pass to ``check_group_disjointness``."""
    index: dict[str, GroupKeys] = {}
    for manifest in manifests:
        keys = extract_group_keys(manifest)
        if keys.item_id in index:
            raise ValueError(f"duplicate dataset item id {keys.item_id!r}")
        index[keys.item_id] = keys
    return index
