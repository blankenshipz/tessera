"""What one Salad attempt actually asked the provider for, for its campaign receipt.

Read from the route's own reviewed selection (the latest ``remote_execution.state`` of the
attempt's route, the same selection the create body was built from), not from the operator
profile file, which may have changed since: the profile name, whole vCPUs, memory, disk, GPU
class and count, and the Salad priority requested. An attempt with no route yet (never
proposed) has no section. Read-only; a route state that cannot be read gives no section
rather than a guess.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from .route_state_lookup import ROUTE_LATEST_STATE_SQL
from .salad_alternate_profiles import attempt_profile

# Salad runs a container group without a GPU at its lowest priority whatever is sent (see
# ``salad_http``); the receipt says so instead of echoing the requested value as fact.
CPU_PRIORITY = "provider_lowest_for_cpu_only"


def attempt_resources(connection: sqlite3.Connection, attempt_id: str) -> dict[str, Any] | None:
    """The ``salad_resources`` receipt section of one attempt, or None (not a Salad attempt,
    no route yet, or an unreadable route state)."""
    row = connection.execute(
        "SELECT route_id FROM campaign_salad_attempts WHERE attempt_id=?", (attempt_id,)
    ).fetchone()
    if row is None or row["route_id"] is None:
        return None
    state = connection.execute(ROUTE_LATEST_STATE_SQL, (row["route_id"],)).fetchone()
    if state is None:
        return None
    try:
        selection = json.loads(state["payload_json"])["proposal"]["selection"]
        resources = selection["resources"]
        salad = selection["salad"] or {}
        cpu_millicores = int(resources["cpu_millicores"])
        gpu_count = int(resources["gpu_count"])
        section = {
            "profile": attempt_profile(connection, attempt_id),
            "vcpus": cpu_millicores // 1000,
            "memory_mb": int(resources["memory_mb"]),
            "disk_mb": int(resources["disk_mb"]),
            "gpu_class": resources.get("gpu_class"),
            "gpu_count": gpu_count,
            "priority": (salad.get("priority") or "high") if gpu_count else CPU_PRIORITY,
        }
    except (KeyError, TypeError, ValueError):
        return None
    return section
