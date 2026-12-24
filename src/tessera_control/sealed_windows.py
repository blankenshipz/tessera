"""The date seal on data cuts (ADR 0345): which cuts and exports may leave the data API.

A locked plan names connectors whose rows dated in its sealed window (inclusive UTC days,
``plan_seals.plan_sealed_windows``) may no longer leave through a cut. For a sealed connector
a cut is allowed only when its event range cannot meet any of that connector's windows:

* an ``as_of_cut`` whose ``event_bound``'s last instant is before the window's first day
  (midnight UTC of ``start``), the comparison of ``fold_input_tail.tail_refusal``'s sealed
  branch; or
* an ``as_of_cut`` whose ``event_floor`` is after the window's last day (a day floor after
  ``end``; an instant floor at or after the midnight that follows ``end``).

Anything else is refused with ``sealed_window_refused``: an unbounded cut, a bound inside or
after the window with no clearing floor, and every ``log_export``. The rule reads event
dates, not knowledge time. When the windows cannot be read every cut and export of every
connector is refused with ``plan_seal_unreadable``. Nothing here writes; the detail of a
refusal names the connector and the window days only, never a plan, project or experiment.

A window its plan released after scoring (``sealed_window_releases``) no longer seals. The
release is matched on the experiment, connector and exact days, so another experiment's window on
the same connector still seals. Unreadable release rows make the windows unreadable.

Plugin reads that open a connector log directly use the public ``read_ceiling``: the first day
any locked plan seals for the logs they read. Such a read serves nothing dated on or after that
day, for any principal, which is what a cut with an ``event_bound`` before the window may hold.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .fold_input_tail import last_instant
from .plan_seals import PLAN_SEAL_UNREADABLE, SealedWindow, plan_sealed_windows
from .sealed_window_releases import released_windows
from .store import Conflict, _connect

SEALED_WINDOW_REFUSED = "sealed_window_refused"
UNREADABLE_DETAIL = "the plan seals could not be read"


def _midnight(day: str) -> datetime:
    return datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC)


def _first_instant(value: str) -> datetime:
    """The first instant a floor keeps: a day from its midnight, an instant itself."""
    if len(value) == 10:
        return _midnight(value)
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def clears(window: SealedWindow, *, event_bound: str | None, event_floor: str | None) -> bool:
    """True when an ``as_of_cut`` with this bound and floor cannot hold a row in ``window``.
    Raises ``ValueError`` (or ``TypeError`` for a non-string) for a bound or floor that is not
    a UTC day or ``...Z`` instant."""
    if event_bound is not None and last_instant(event_bound) < _midnight(window.start):
        return True
    if event_floor is not None:
        return _first_instant(event_floor) >= _midnight(window.end) + timedelta(days=1)
    return False


def window_refusal(
    windows: Iterable[SealedWindow],
    *,
    connector_id: str,
    kind: str | None,
    event_bound: str | None,
    event_floor: str | None,
) -> str | None:
    """The ``sealed_window_refused`` detail for a cut of ``connector_id``, or None."""
    for window in windows:
        if window.connector_id != connector_id:
            continue
        allowed = False
        if kind == "as_of_cut":
            try:
                allowed = clears(window, event_bound=event_bound, event_floor=event_floor)
            except (ValueError, TypeError):  # fail closed on any malformed bound or floor
                allowed = False
        if not allowed:
            # A request says ``log_export``; the manifest a log export writes says ``log``.
            what = "a log export" if kind in {"log_export", "log"} else "this cut"
            return (
                f"{SEALED_WINDOW_REFUSED}: connector {connector_id} rows dated "
                f"{window.start} to {window.end} are sealed by a locked plan, and {what} can "
                "reach them (only an as_of_cut whose event_bound is before the window or whose "
                "event_floor is after it may leave)"
            )
    return None


def read_windows(connection: sqlite3.Connection) -> list[SealedWindow]:
    """The instance's sealed windows that are not released; ``Conflict(plan_seal_unreadable)``
    when the windows or the releases are unreadable."""
    try:
        windows = plan_sealed_windows(connection)
        released = {item.key for item in released_windows(connection)}
        return [
            window
            for window in windows
            if (window.experiment_id, window.connector_id, window.start, window.end) not in released
        ]
    except Exception:  # PlanSealRefused, or a database or hook failure: fail closed
        raise Conflict(f"{PLAN_SEAL_UNREADABLE}: {UNREADABLE_DETAIL}") from None


def check_request(
    connection: sqlite3.Connection,
    request: Mapping[str, Any],
    *,
    windows: Sequence[SealedWindow] | None = None,
) -> None:
    """Refuse a stored or proposed cut request whose event range meets a sealed window.
    ``windows`` (from ``read_windows`` on the same connection) saves re-reading them when one
    command checks several requests."""
    if windows is None:
        windows = read_windows(connection)
    refused = window_refusal(
        windows,
        connector_id=request["connector_id"],
        kind=request.get("kind"),  # a request without a kind clears nothing
        event_bound=request.get("event_bound"),
        event_floor=request.get("event_floor"),
    )
    if refused is not None:
        raise Conflict(refused)


def revision_bytes(connection: sqlite3.Connection) -> bytes:
    """The declared windows and the releases, for a read revision; a fixed marker when either is
    unreadable (the read itself then refuses). With no release the bytes are the windows alone,
    as before releases existed."""
    try:
        windows = plan_sealed_windows(connection)
        released = sorted((*item.key, item.entry_hash) for item in released_windows(connection))
    except Exception:
        return b"sealed-windows:unreadable"
    rows = sorted({(w.module_id, w.experiment_id, w.connector_id, w.start, w.end) for w in windows})
    suffix = f":released:{released!r}" if released else ""
    return ("sealed-windows:" + repr(rows) + suffix).encode()


# -- plugin reads that open a connector log directly ---------------------------------------


@dataclass(frozen=True)
class ReadCeiling:
    """The earliest sealed window over the connectors a plugin read draws on. The read may
    serve only facts dated before ``start``."""

    connector_id: str
    start: str
    end: str

    def refusal(self, day: str) -> str | None:
        """The ``sealed_window_refused`` detail for a read dated ``day`` (``YYYY-MM-DD``), or
        None when the day is before the window. A day after the window is refused too: what
        such a read shows (who is still listed, say) depends on what happened inside it."""
        if day < self.start:
            return None
        return (
            f"{SEALED_WINDOW_REFUSED}: connector {self.connector_id} rows dated {self.start} "
            f"to {self.end} are sealed by a locked plan, and a read dated {day} depends on "
            f"them (only a read dated before {self.start} is served)"
        )


def read_ceiling(database_path: Path | str, connector_ids: Iterable[str]) -> ReadCeiling | None:
    """Public for plugins: the earliest window any locked plan seals for ``connector_ids``, or
    None when none does. It takes no principal: the seal binds every one, the owner included.
    Raises ``Conflict(plan_seal_unreadable)`` when the windows, or the control database that
    records them, cannot be read (fail closed)."""
    wanted = frozenset(connector_ids)
    path = Path(database_path)
    if not path.is_file():  # never create one here, and never read "no database" as unsealed
        raise Conflict(f"{PLAN_SEAL_UNREADABLE}: {UNREADABLE_DETAIL}")
    connection = _connect(path)
    try:
        found = [w for w in read_windows(connection) if w.connector_id in wanted]
    finally:
        connection.close()
    if not found:
        return None
    first = min(found, key=lambda w: (w.start, w.end, w.connector_id))
    return ReadCeiling(first.connector_id, first.start, first.end)
