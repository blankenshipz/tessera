"""Group-disjoint split verification over declared group keys. Pure Python, no I/O."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from itertools import combinations
from typing import Annotated, Literal

from pydantic import Field, model_validator

from tessera_robotics.models import (
    GroupDisjointSplitPolicy,
    Identifier,
    SplitAxis,
    StrictModel,
    require_other_source,
)

SplitName = Literal["train", "eval", "holdout"]


class GroupKeys(StrictModel):
    """The groups one dataset item belongs to. ``cell`` is None for items without a robot cell."""

    item_id: Identifier
    task: Identifier
    scene: Identifier
    object_keys: Annotated[tuple[Identifier, ...], Field(strict=False)] = ()
    cell: Identifier | None = None
    capture_session: Identifier
    # Set for generated scenes: the capture session the scene was generated from, never its own.
    source_capture_session: Identifier | None = None

    @model_validator(mode="after")
    def _not_its_own_source(self) -> GroupKeys:
        require_other_source(self.capture_session, self.source_capture_session)
        return self

    @property
    def effective_capture_session(self) -> str:
        """The source capture session of a generated scene, else the item's own session."""
        return self.source_capture_session or self.capture_session


class GroupOverlap(StrictModel):
    """One group found in two splits, with the items that put it there."""

    axis: SplitAxis
    group: str
    left_split: SplitName
    right_split: SplitName
    left_items: tuple[str, ...]
    right_items: tuple[str, ...]


class SplitOverlapReport(StrictModel):
    """``passed`` needs zero overlaps, resolved lineage, and enough holdout groups on every
    disjoint axis.

    ``unresolved_sources`` lists capture sessions whose origin is unknown: a generated scene names
    them as its source, but no given item describes them, or its sources only lead round a loop
    and never reach an original capture. Leakage cannot be ruled out then. A loop of one, an item
    that is its own source, is refused earlier, by ``GroupKeys``.

    ``items_without_key`` lists, per axis, items that declare no group there (a human video has
    no robot cell). They cannot overlap on that axis, and are listed so that is visible.
    """

    passed: bool
    checked_axes: tuple[SplitAxis, ...]
    overlaps: tuple[GroupOverlap, ...]
    unresolved_sources: tuple[str, ...]
    item_counts: dict[SplitName, int]
    holdout_group_counts: dict[SplitAxis, int]
    insufficient_holdout_axes: tuple[SplitAxis, ...]
    items_without_key: dict[SplitAxis, tuple[str, ...]]

    @property
    def zero_leakage(self) -> bool:
        return not self.overlaps and not self.unresolved_sources


KeySource = Mapping[str, GroupKeys] | Iterable[GroupKeys]


def _items(source: KeySource) -> tuple[GroupKeys, ...]:
    items = tuple(source.values() if isinstance(source, Mapping) else source)
    for item in items:
        if not isinstance(item, GroupKeys):
            raise TypeError("split keys must be GroupKeys")
    return items


def _capture_roots(items: Iterable[GroupKeys]) -> dict[str, str]:
    """Map every capture session to the root of its generation lineage.

    A scene may be generated from a generated scene, so one step to the source is not enough:
    all sessions connected by a source link are one group.
    """
    parent: dict[str, str] = {}

    def find(session: str) -> str:
        parent.setdefault(session, session)
        while parent[session] != session:
            session = parent[session]
        return session

    for child, source in sorted((i.capture_session, i.effective_capture_session) for i in items):
        child_root, source_root = find(child), find(source)
        if child_root != source_root:
            parent[child_root] = source_root
    return {session: find(session) for session in parent}


def _unresolved_sources(
    split_items: Iterable[GroupKeys], known_items: Iterable[GroupKeys]
) -> tuple[str, ...]:
    """Sessions reached from a split item whose lineage does not end at an original capture."""
    sources: dict[str, set[str]] = {}
    for item in known_items:
        sources.setdefault(item.capture_session, set()).add(item.effective_capture_session)
    unresolved: set[str] = set()
    for session in {item.capture_session for item in split_items}:
        seen: set[str] = set()
        waiting = [session]
        while waiting:
            current = waiting.pop()
            if current not in seen:
                seen.add(current)
                waiting.extend(sources.get(current, ()))
        if unknown := seen - sources.keys():
            unresolved |= unknown
        elif not any(origin in sources[origin] for origin in seen):  # a loop
            unresolved.add(session)
    return tuple(sorted(unresolved))


def _groups(item: GroupKeys, axis: SplitAxis, roots: Mapping[str, str]) -> tuple[str, ...]:
    if axis == "capture_session":
        return (roots[item.capture_session],)
    if axis == "object":
        return item.object_keys
    value = {"task": item.task, "scene": item.scene, "cell": item.cell}[axis]
    return () if value is None else (value,)


def check_group_disjointness(
    train_keys: KeySource,
    eval_keys: KeySource,
    holdout_keys: KeySource,
    policy: GroupDisjointSplitPolicy,
    *,
    lineage_keys: KeySource = (),
) -> SplitOverlapReport:
    """Check that no group is shared by any two splits on the policy's axes.

    Each split is an iterable of ``GroupKeys`` or a mapping of item id to ``GroupKeys``.
    ``lineage_keys`` describes items that are in no split, such as an intermediate generated
    scene or its original capture. They only resolve lineage. A source session that neither a
    split nor ``lineage_keys`` describes fails the check.

    The check trusts the declared keys: a generated scene that does not declare its source capture
    session cannot be recognised as one.
    """
    splits: dict[SplitName, tuple[GroupKeys, ...]] = {
        "train": _items(train_keys),
        "eval": _items(eval_keys),
        "holdout": _items(holdout_keys),
    }
    split_items = [item for items in splits.values() for item in items]
    known_items = [*split_items, *_items(lineage_keys)]
    roots = _capture_roots(known_items)
    unresolved = _unresolved_sources(split_items, known_items)
    overlaps: list[GroupOverlap] = []
    holdout_counts: dict[SplitAxis, int] = {}
    without_key: dict[SplitAxis, tuple[str, ...]] = {}
    for axis in policy.disjoint_axes:
        members: dict[SplitName, dict[str, set[str]]] = {}
        missing: set[str] = set()
        for name, items in splits.items():
            members[name] = {}
            for item in items:
                groups = _groups(item, axis, roots)
                if not groups:
                    missing.add(item.item_id)
                for group in groups:
                    members[name].setdefault(group, set()).add(item.item_id)
        for left, right in combinations(members, 2):
            for group in sorted(members[left].keys() & members[right].keys()):
                overlaps.append(
                    GroupOverlap(
                        axis=axis,
                        group=group,
                        left_split=left,
                        right_split=right,
                        left_items=tuple(sorted(members[left][group])),
                        right_items=tuple(sorted(members[right][group])),
                    )
                )
        holdout_counts[axis] = len(members["holdout"])
        if missing:
            without_key[axis] = tuple(sorted(missing))
    insufficient = tuple(
        axis for axis, count in holdout_counts.items() if count < policy.min_holdout_groups
    )
    return SplitOverlapReport(
        passed=not overlaps and not unresolved and not insufficient,
        checked_axes=policy.disjoint_axes,
        overlaps=tuple(overlaps),
        unresolved_sources=unresolved,
        item_counts={name: len(items) for name, items in splits.items()},
        holdout_group_counts=holdout_counts,
        insufficient_holdout_axes=insufficient,
        items_without_key=without_key,
    )
