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
operator files may say: the width an installation actually runs is set in those files (4 while
the control database uses SQLite's rollback journal, where more concurrent routes jammed it).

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

ROUTE_WIDTH_HARD_CAP = 64


def is_route_width(value: object) -> bool:
    """A non-bool integer from 1 to ``ROUTE_WIDTH_HARD_CAP``."""
    return type(value) is int and 1 <= value <= ROUTE_WIDTH_HARD_CAP


ROUTE_WIDTH_ERROR = f"must be an integer from 1 to {ROUTE_WIDTH_HARD_CAP}"
