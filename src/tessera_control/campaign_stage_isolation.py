"""Stage-failure isolation (ADR 0234): what one stage's failure or unknown outcome holds.

A spec's ``on_stage_failure`` (campaign-wide, optionally per stage; the failing stage's own value
governs) is ``continue`` or ``stop``:

* ``stop`` is the fail-fast stop of ADR 0038: the failure becomes the campaign's stop reason
  (``stage_failed:<key>:<reason>``), no further stage is admitted, and an unknown outcome blocks
  the whole campaign.
* ``continue`` (the default of a v2 spec) holds only the stage's transitive dependants. A failed
  stage's dependants are ``skipped`` (they never run on a missing input); a ``blocked_unknown``
  stage's dependants wait (they never run on an unproven input). Every other stage keeps
  reserving and running under the same caps (campaign cap, width, concurrency, the provider
  exposure gates). When no stage can still make progress and one is ``blocked_unknown``, the
  campaign blocks as before, with a named needs-operator stop reason the stuck detector clocks.

Nothing here touches money: an unknown attempt keeps its hold inside ``held_cents``, so the
campaign cap still bounds every new reservation, and nothing is settled or freed here.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from .campaign_models import STAGE_FAILURE_CONTINUE, STAGE_FAILURE_STOP, NormalSpec

CONTINUE = STAGE_FAILURE_CONTINUE
STOP = STAGE_FAILURE_STOP

# The stop reason of a campaign blocked because every stage that is left waits on an unknown
# outcome. It names the stage holding the rest; it is operational (the block clears it).
UNKNOWN_HOLDS_REST_PREFIX = "needs_operator:unknown_holds_rest:"
# The stuck detector's bound on such a block before it reports ``blocked_past_bound``.
BLOCKED_BOUND_SECONDS = 1800

STAGE_FAILED_EVENT = "campaign.stage_failed"
STAGE_HELD_EVENT = "campaign.stage_held_unknown"
RESERVATION_WAITING_EVENT = "campaign.reservation_waiting"

_TERMINAL = frozenset(
    {"succeeded", "failed", "refused_budget", "blocked_unknown", "cancelled", "skipped"}
)


def isolates(spec: NormalSpec, key: str) -> bool:
    """True when a failure or unknown outcome of ``key`` holds only its dependants."""
    return spec.failure_policy(key) == CONTINUE


def stage_inputs(spec: NormalSpec, key: str) -> list[str]:
    return [item.stage for item in spec.stage(key).inputs if item.kind == "stage" and item.stage]


def dependants(spec: NormalSpec, key: str) -> list[str]:
    """Every stage that reads ``key``'s output, directly or through another stage (sorted)."""
    readers: dict[str, set[str]] = {}
    for stage in spec.stages:
        for source in stage_inputs(spec, stage.key):
            readers.setdefault(source, set()).add(stage.key)
    seen: set[str] = set()
    todo = [key]
    while todo:
        for reader in readers.get(todo.pop(), ()):
            if reader not in seen:
                seen.add(reader)
                todo.append(reader)
    return sorted(seen)


def held(spec: NormalSpec, statuses: Mapping[str, str]) -> set[str]:
    """Stages that are ``blocked_unknown`` or (transitively) read one."""
    out: set[str] = set()
    for key, status in statuses.items():
        if status == "blocked_unknown":
            out.add(key)
            out.update(dependants(spec, key))
    return out


def progress_possible(
    spec: NormalSpec, statuses: Mapping[str, str], waiting: Iterable[str] = ()
) -> bool:
    """True while some stage that is not final, not held by an unknown outcome and not waiting
    on one for its reservation can still move."""
    blocked = held(spec, statuses) | set(waiting)
    return any(
        status not in _TERMINAL and key not in blocked for key, status in statuses.items()
    )


def is_unknown_hold_reason(stop_reason: object) -> bool:
    return isinstance(stop_reason, str) and stop_reason.startswith(UNKNOWN_HOLDS_REST_PREFIX)
