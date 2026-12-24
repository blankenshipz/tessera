"""Splits a forecast change into new data, revisions and weight updates, in that fixed order.

With P and C the previous and current snapshots, and v and w the previous and current weights:

====  ==============================================  =========
step  inputs                                          weights
====  ==============================================  =========
f0    P                                               v
f1    P moved to C's as-of time, plus C's new keys    v
f2    C                                               v
f3    C                                               w
====  ==============================================  =========

``new_data = f1 - f0``, ``revisions = f2 - f1``, ``weight_updates = f3 - f2``. The terms add up
to ``f3 - f0``. Another order would give other terms, so the order never changes.

A key is an (entity, event time). Precisely:

* **new data** is every key in C but not in P, at C's value, even if it was already revised
  between the two snapshots. It also holds the effect of time passing: in f1 the inputs kept from
  P have their ages counted from C's as-of time;
* **revisions** are keys of P whose vintage is different in C, and keys of P withdrawn from C. A
  re-release of the same value belongs here too, as it can matter through its age. Both snapshots
  must have one cut lead and one delay per entity, or a key could go missing without having been
  withdrawn. Only an entity new in C may have a delay that P does not record;
* **weight updates** are the change of weights alone, on C.

Every state is run twice and a forecast that does not repeat is refused, since the split would
then contain noise.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

from ._common import Clock, SnapshotRefused, parameter, row_labels, seconds
from ._forecast import difference, run_twice, size
from .freeze import by_key, check_manifest, model_inputs

ORDER = ("new_data", "revisions", "weight_updates")
_VINTAGE = ("known_at", "release", "value")


def _check_settings(previous: Any, current: Any) -> None:
    if previous["cut_lead_seconds"] != current["cut_lead_seconds"]:
        raise SnapshotRefused("snapshot_settings_differ", "the snapshots have different cut leads")
    old, new = previous["delays"], current["delays"]
    if (old is None) != (new is None):
        raise SnapshotRefused("snapshot_settings_differ", "only one snapshot records its delays")
    for entity in sorted(old or ()):
        if old[entity] != new.get(entity):
            raise SnapshotRefused(
                "snapshot_settings_differ", f"the snapshots have different delays for {entity!r}"
            )


def attribute_change(
    forecast: Callable[[list[dict[str, Any]], Any], Any],
    *,
    previous_snapshot: Any,
    previous_weights: Any,
    current_snapshot: Any,
    current_weights: Any,
    revision_threshold: float,
    previous_evidence_class: str | None = None,
    current_evidence_class: str | None = None,
) -> dict[str, Any]:
    """The split of ``forecast(inputs, weights)``, by component and in size.

    ``weights`` are passed through untouched and the forecast must not change them. Without
    weight updates, pass the same weights twice.

    A snapshot has no evidence class inside. Give the classes of the records they came from, both
    or neither, to have two different ones refused; the result then carries the class.

    Two descriptive flags: ``revision_effect_large`` when any component's revision term is
    larger than ``revision_threshold`` (the design treats that as a data incident to look into the
    same day), and ``weight_effect_exceeds_new_data`` when the mean absolute weight term is
    larger than the mean absolute new-data term."""
    threshold = parameter(revision_threshold, "revision_threshold", low=0.0)
    tags = row_labels(
        [
            ("the previous snapshot", {"evidence_class": previous_evidence_class}),
            ("the current snapshot", {"evidence_class": current_evidence_class}),
        ]
    )
    before = by_key(check_manifest(previous_snapshot, "the previous snapshot"))
    after = by_key(check_manifest(current_snapshot, "the current snapshot"))
    clock = Clock()
    start = clock.instant(previous_snapshot["as_of"], "the previous as_of")
    end = clock.instant(current_snapshot["as_of"], "the current as_of")
    if start > end:
        raise SnapshotRefused("snapshot_order_invalid", "the previous snapshot is the later one")
    _check_settings(previous_snapshot, current_snapshot)

    kept: dict[tuple[str, str], dict[str, Any]] = {}
    revised, withdrawn = [], []
    for key, item in before.items():
        now = after.get(key)
        if now is not None and all(item[name] == now[name] for name in _VINTAGE):
            kept[key] = now
            continue
        (withdrawn if now is None else revised).append(key)
        known_at = clock.instant(item["known_at"], "known_at")
        event = clock.event(item["event_time"], "event_time")[1]
        kept[key] = {
            **item,
            "age_seconds": seconds(end - known_at),
            "event_age_seconds": seconds(end - event),
        }
    arrived = after.keys() - before.keys()
    middle = {**kept, **{key: after[key] for key in arrived}}
    order = sorted(middle, key=lambda key: (key[0], clock.event(key[1], "event_time")[1]))

    states = [
        run_twice(forecast, model_inputs(previous_snapshot), previous_weights),
        run_twice(forecast, [middle[key] for key in order], previous_weights),
        run_twice(forecast, model_inputs(current_snapshot), previous_weights),
        run_twice(forecast, model_inputs(current_snapshot), current_weights),
    ]
    terms = {name: difference(states[step + 1], states[step]) for step, name in enumerate(ORDER)}
    total = difference(states[3], states[0])
    residual = {}
    for name in total:
        residual[name] = total[name] - math.fsum(terms[term][name] for term in ORDER)
        # The four differences, their sum and the residual itself each round by at most one unit
        # in the last place of the largest state.
        if abs(residual[name]) > 6 * math.ulp(max(abs(state[name]) for state in states)):
            raise SnapshotRefused("split_not_additive", f"the terms of {name} do not add up")
    sizes = {name: size(terms[name]) for name in ORDER}

    def named(keys: Any) -> list[dict[str, str]]:
        return [{"entity": entity, "event_time": event} for entity, event in sorted(keys)]

    return {
        "kind": "change_attribution",
        **tags,
        "order": list(ORDER),
        "previous_digest": previous_snapshot["snapshot_digest"],
        "current_digest": current_snapshot["snapshot_digest"],
        "previous_forecast": states[0],
        "current_forecast": states[3],
        "total_change": total,
        "terms": terms,
        "residual": residual,  # floating-point rounding only
        "sizes": sizes,
        "new_inputs": named(arrived),
        "revised_inputs": named(revised),
        "withdrawn_inputs": named(withdrawn),
        "revision_threshold": threshold,
        "flags": {
            "revision_effect_large": sizes["revisions"]["max_abs"] > threshold,
            "weight_effect_exceeds_new_data": (
                sizes["weight_updates"]["mean_abs"] > sizes["new_data"]["mean_abs"]
            ),
        },
    }
