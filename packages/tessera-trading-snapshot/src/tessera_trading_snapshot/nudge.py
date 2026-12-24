"""The nudge test: move the inputs within their normal revisions and see how far a forecast moves.

The normal range of an input comes from its own history: the changes between successive vintages
of one event (later minus earlier), over every vintage known at the snapshot's cut. An unchanged
re-release counts as a change of zero. The range runs from the ``1 - quantile`` to the
``quantile`` point of those changes, widened to include zero. With ``scale="relative"`` changes
are shares of the earlier value's size, and nudges are shares of the current value's size.

An input without ``min_revisions`` past changes cannot be nudged. It is listed, because the test
says nothing about it. ``families`` pools the changes of several entities into one range.

Nudges are fixed, not sampled:

1. everything to its low end, then everything to its high end;
2. each family alone to each end;
3. **corners** from the results of 2: every family at once, each at the end that raised the forecast
   most, then each at the end that lowered it most. Without them, inputs that the forecast adds and
   subtracts would cancel in 1 and look harmless;
4. the same two steps for each input alone, since the inputs of one family can cancel too.
   ``single_inputs=False`` leaves this out, for a slow forecast with many inputs.

A forecast with several components has two corners for each. A nudge equal to an earlier one is
listed with the same movement but not run again, and one that moves no input is left out.
``draws`` adds that many seeded random ones, uniform within the ranges.

With step 4, the corners reach the largest movement within the ranges when the forecast is a sum of
one-input terms that each only rise or only fall, as a linear one is. When inputs interact it can
be missed: two inputs that only matter together show nothing alone. Random draws may help there.

Nudged inputs never existed, so the result is always labelled synthetic. It is a measurement
against the caller's tolerance, not a verdict.
"""

from __future__ import annotations

import random
from collections.abc import Callable, Mapping
from typing import Any, Literal

from ._common import (
    SnapshotRefused,
    check_mapping,
    check_text,
    count_parameter,
    finite,
    labels,
    parameter,
    quantile,
)
from ._forecast import difference, run_twice, size
from .freeze import check_manifest, freeze, make_view, model_inputs, visible_vintages

Scale = Literal["absolute", "relative"]
SCALES = ("absolute", "relative")
ENDS = ("low", "high")


def _family(entity: str, families: Mapping[str, str] | None) -> str:
    if families is None:
        return entity
    if entity not in families:
        raise SnapshotRefused("family_missing", f"{entity!r} has no family")
    return check_text(families[entity], f"family of {entity}")


def revision_ranges(
    rows: Any,
    snapshot: Any,
    *,
    quantile: float,
    min_revisions: int,
    scale: Scale,
    families: Mapping[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """By family (or entity): ``revisions`` counted, and ``low`` and ``high``, which are ``None``
    with fewer than ``min_revisions``. ``rows`` must be the store ``snapshot`` was frozen from."""
    share = parameter(quantile, "quantile", low=0.5, high=1.0)
    if share == 0.5:
        raise SnapshotRefused("parameter_invalid", "quantile must be above 0.5")
    least = count_parameter(min_revisions, "min_revisions")
    if scale is None:
        raise SnapshotRefused("parameter_missing", "scale is required and has no default")
    if scale not in SCALES:
        raise SnapshotRefused("parameter_invalid", f"scale must be one of {SCALES}")
    if families is not None:
        check_mapping(families, "families")
    check_manifest(snapshot)
    where = {name: snapshot[name] for name in ("as_of", "cut_time", "delays")}
    if freeze(rows, **where)["snapshot_digest"] != snapshot["snapshot_digest"]:
        raise SnapshotRefused("rows_snapshot_mismatch", "these rows do not give this snapshot")

    changes: dict[str, list[float]] = {
        _family(item["entity"], families): [] for item in snapshot["inputs"]
    }
    for (entity, event_time), vintages in visible_vintages(rows, make_view(**where)).items():
        found = changes.setdefault(_family(entity, families), [])
        for earlier, later in zip(vintages, vintages[1:], strict=False):
            name = f"a revision of {entity} at {event_time}"
            change = later.value - earlier.value
            if scale == "relative":
                if earlier.value == 0.0:
                    raise SnapshotRefused("relative_revision_undefined", f"{name} starts from 0")
                change /= abs(earlier.value)
            found.append(finite(change, name))
    return {family: _band(changes[family], share, least) for family in sorted(changes)}


def _band(changes: list[float], share: float, least: int) -> dict[str, Any]:
    if len(changes) < least:
        return {"revisions": len(changes), "low": None, "high": None}
    return {
        "revisions": len(changes),
        "low": min(0.0, quantile(changes, 1.0 - share)),
        "high": max(0.0, quantile(changes, share)),
    }


Moves = dict[int, float]  # the step of each input that moves, by its position


def _corners(pushes: list[list[tuple[Moves, dict[str, float]]]]) -> list[tuple[dict, Moves]]:
    """(description, moves) of the two corners of each forecast component.

    ``pushes`` has, for each family or input, its moves to either end with the forecast change
    each one made alone. A corner joins the moves that changed the component most in one direction;
    what does not move it that way stays where it is."""
    found = []
    for component in pushes[0][0][1]:
        up: Moves = {}
        down: Moves = {}
        for ends in pushes:
            moves, change = max(ends, key=lambda end: end[1][component])
            if change[component] > 0:
                up.update(moves)
            moves, change = min(ends, key=lambda end: end[1][component])
            if change[component] < 0:
                down.update(moves)
        found.append(({"component": component, "direction": "up"}, up))
        found.append(({"component": component, "direction": "down"}, down))
    return found


def nudge_test(
    rows: Any,
    snapshot: Any,
    forecast: Callable[[list[dict[str, Any]]], Any],
    *,
    quantile: float,
    min_revisions: int,
    tolerance: float,
    scale: Scale,
    families: Mapping[str, str] | None = None,
    draws: int = 0,
    seed: int | None = None,
    single_inputs: bool = True,
    snapshot_evidence_class: str | None = None,
) -> dict[str, Any]:
    """Every nudge and how far it moved the forecast.

    ``forecast`` takes the snapshot's inputs (see :func:`~.freeze.model_inputs`) and returns a
    number, a list or a mapping of numbers. A movement is the largest absolute change of any
    component, in the forecast's own units, as is ``tolerance``. ``barely_moves`` covers only the
    nudged inputs; ``inputs_not_nudged`` lists the others.

    A snapshot has no evidence class inside; the result carries ``snapshot_evidence_class``, the
    class of the record it came from, when given."""
    allowed = parameter(tolerance, "tolerance", low=0.0)
    count_parameter(draws, "draws", 0)
    if draws and (isinstance(seed, bool) or not isinstance(seed, int)):
        raise SnapshotRefused("seed_missing", "random draws need an integer seed")
    if not isinstance(single_inputs, bool):
        raise SnapshotRefused("parameter_invalid", "single_inputs must be true or false")
    tags = labels([], evidence_class=snapshot_evidence_class, synthetic=True)
    ranges = revision_ranges(
        rows,
        snapshot,
        quantile=quantile,
        min_revisions=min_revisions,
        scale=scale,
        families=families,
    )
    inputs = model_inputs(snapshot)
    family_of = [_family(item["entity"], families) for item in inputs]
    present = set(family_of)
    usable = {f: b for f, b in ranges.items() if f in present and b["low"] is not None}
    if not usable:
        raise SnapshotRefused("no_revision_history", "no input has min_revisions past revisions")
    if not any(band["low"] or band["high"] for band in usable.values()):
        raise SnapshotRefused("revision_range_empty", "no revision range moves any input")

    def moved(moves: Moves) -> list[dict[str, Any]]:
        out = model_inputs(snapshot)
        for index, move in moves.items():
            item = out[index]
            step = move * (abs(item["value"]) if scale == "relative" else 1.0)
            item["value"] = finite(item["value"] + step, f"nudged {item['entity']}")
        return out

    base = run_twice(forecast, model_inputs(snapshot))
    nudges: list[dict[str, Any]] = []
    known = {(): dict.fromkeys(base, 0.0)}  # forecast changes, by what was moved

    def measure(described: dict[str, Any], moves: Moves) -> dict[str, float]:
        key = tuple(sorted(moves.items()))
        if key not in known:
            known[key] = difference(run_twice(forecast, moved(moves)), base)
        if moves:
            nudges.append({**described, "movement": size(known[key])["max_abs"]})
        return known[key]

    def push(indexes: list[int], end: str) -> Moves:
        steps = {index: usable[family_of[index]][end] for index in indexes}
        return {index: step for index, step in steps.items() if step}

    def push_each(units: list[tuple[dict[str, Any], list[int]]], of: str) -> None:
        """Each unit alone to each end, then the corners those results point to."""
        pushes = []
        for described, indexes in units:
            both = [(end, push(indexes, end)) for end in ENDS]
            pushes.append(
                [(moves, measure({**described, "end": end}, moves)) for end, moves in both]
            )
        for described, moves in _corners(pushes):
            measure({"pattern": "corner", "of": of, **described}, moves)

    movable = [index for index, family in enumerate(family_of) if family in usable]
    for end in ENDS:
        measure({"pattern": "all", "end": end}, push(movable, end))
    push_each(
        [
            (
                {"pattern": "single", "family": family},
                [index for index in movable if family_of[index] == family],
            )
            for family in usable
        ],
        "family",
    )
    if single_inputs:
        push_each(
            [
                (
                    {
                        "pattern": "single_input",
                        "entity": inputs[index]["entity"],
                        "event_time": inputs[index]["event_time"],
                    },
                    [index],
                )
                for index in movable
            ],
            "input",
        )
    generator = random.Random(seed)
    for draw in range(draws):
        steps = {
            index: generator.uniform(
                usable[family_of[index]]["low"], usable[family_of[index]]["high"]
            )
            for index in movable
        }
        measure({"pattern": "random", "draw": draw}, steps)

    largest = max(nudge["movement"] for nudge in nudges)
    return {
        "kind": "nudge_test",
        **tags,
        "snapshot_digest": snapshot["snapshot_digest"],
        "quantile": float(quantile),
        "min_revisions": min_revisions,
        "scale": scale,
        "single_inputs": single_inputs,
        "draws": draws,
        "seed": seed if draws else None,
        "ranges": ranges,
        "inputs_nudged": len(movable),
        "inputs_not_nudged": [
            {"entity": item["entity"], "event_time": item["event_time"]}
            for item, family in zip(inputs, family_of, strict=True)
            if family not in usable
        ],
        "base_forecast": base,
        "nudges": nudges,
        "max_movement": largest,
        "tolerance": allowed,
        "barely_moves": largest <= allowed,
    }
