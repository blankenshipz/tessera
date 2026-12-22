"""The installation hard cap on a Salad route width (ADR 0254, amending ADR 0208).

Three operator settings bound how many paid Salad routes run at once: control's
``salad_max_concurrent_routes`` (campaign-providers file), each executor's
``max_concurrent_paid_routes`` (executor config) and each guardian's
``max_open_billable_frames`` (guardian config). The operator's files are the real ceiling; this
module only bounds what those files may say, so a width is raised by editing a file, not code.

``ROUTE_WIDTH_HARD_CAP`` was 16 under ADR 0254; ADR 0275 (bigger Salad machines and route
width) raises it to 64, the project concurrency hard cap
(``concurrency_ceiling.HARD_PROJECT_CONCURRENCY_CAP``), and
``worker_models.SALAD_ROUTE_WIDTH_MAX`` is this same constant. It still only bounds what the
operator files may say: the width an installation actually runs is set in those files. Any of
the three set above ``ROLLBACK_JOURNAL_WIDTH_MAX`` (4) needs the control database in write-ahead
log mode (ADR 0349): on SQLite's rollback journal more concurrent routes jammed it. ``tessera
serve`` and the executor refuse such a width unless they read that mode; deploy-check reports it.

The executor's capacity report (``worker_models.SaladRouteCapacity``) accepts the same cap,
so a report is never refused for a width its executor's config accepts. Deploy order when
raising a width above 4: upgrade control first (it accepts reports from older executors, whose
widths are at most 4), then the executors, then raise the operator files.

Each guardian's own frame limit is ``salad_safety_service.MAX_OPEN_BILLABLE_FRAMES_LIMIT`` (16
since ADR 0275; it was 4), and each executor talks to one guardian (its single
``guardian_socket``), so one executor's real width is min(``max_concurrent_paid_routes``, its
guardian's frames). A wider fleet needs more executor + guardian pairs; the startup width check
sums them and warns when one executor is set wider than one guardian's frame limit.
"""

from __future__ import annotations

import hashlib
import os
from typing import Any

ROUTE_WIDTH_HARD_CAP = 64
# ADR 0349. The widest setting the rollback journal carried; above it the WAL is required.
ROLLBACK_JOURNAL_WIDTH_MAX = 4
# Up to this many routes the guardian's own request share plus the executors' reads fit the
# provider's per-key limit without a common count; above it both sides use one request ledger.
UNSHARED_BUDGET_WIDTH_MAX = 4


def is_route_width(value: object) -> bool:
    """A non-bool integer from 1 to ``ROUTE_WIDTH_HARD_CAP``."""
    return type(value) is int and 1 <= value <= ROUTE_WIDTH_HARD_CAP


ROUTE_WIDTH_ERROR = f"must be an integer from 1 to {ROUTE_WIDTH_HARD_CAP}"


def request_budget_report(guardian_socket: str | None, width: int) -> dict[str, Any]:
    """The ``request_budget`` block of a wide service's ``--check-config`` line (ADR 0349), so
    deploy-check can compare both sides. The socket is named by a short digest, never its path;
    empty (no key at all) at UNSHARED_BUDGET_WIDTH_MAX routes or fewer."""
    if width <= UNSHARED_BUDGET_WIDTH_MAX:
        return {}
    digest = None
    if guardian_socket:
        digest = hashlib.sha256(os.path.normpath(guardian_socket).encode()).hexdigest()[:16]
    return {"request_budget": {"shared": digest is not None, "socket": digest}}


def effective_width(control: object, executor: object, guardian: object) -> dict[str, Any]:
    """The three caps and their minimum, the routes that can really run at once (ADR 0349).

    A cap that is unset (control only: unbounded) or not reported is None. ``effective`` is the
    minimum of the known caps; ``complete`` says whether the executor's and the guardian's caps
    were both known, so an incomplete minimum is only an upper bound. ``bound_by`` names every
    cap equal to the minimum. Read-only arithmetic: nothing is granted or changed."""
    caps = {
        "control": control if type(control) is int else None,
        "executor": executor if type(executor) is int else None,
        "guardian": guardian if type(guardian) is int else None,
    }
    known = {name: value for name, value in caps.items() if value is not None}
    effective = min(known.values()) if known else None
    return {
        **caps,
        "effective": effective,
        "bound_by": [name for name, value in known.items() if value == effective],
        "complete": caps["executor"] is not None and caps["guardian"] is not None,
    }
