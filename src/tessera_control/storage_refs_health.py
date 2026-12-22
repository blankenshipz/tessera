"""Health alert for storage references a restore left held (read-only, no network).

A restore marks every reference ``held`` and ``unverified``
(``storage_refs.hold_references_after_restore``): nothing has checked that the objects still
exist, and a licence's deletion cannot proceed. ``storage_refs_held_after_restore`` stays
raised while any live reference is held and clears when ``tessera storage verify-refs
--release-held`` released them. ``held`` is the signal, not ``verify_level``: a verify without
``--release-held`` raises the level but leaves the reference held.

Only the states ``verify-refs`` checks count (``LIVE_REF_STATES``), so the alert can always be
cleared by the command it asks for.
"""

from __future__ import annotations

import logging
import sqlite3

from .storage_refs import LIVE_REF_STATES, _table_exists

_LOG = logging.getLogger(__name__)
HEALTH_ALERT = "storage_refs_held_after_restore"


def alerts(connection: sqlite3.Connection, org_id: str) -> list[dict[str, str]]:
    """The alert, or nothing. Never raises: a database without the table has no references,
    and an unreadable one must not hide the rest of health (logged)."""
    try:
        if not _table_exists(connection):
            return []
        marks = ",".join("?" for _ in LIVE_REF_STATES)
        # ``+org_id``: one table scan beats an index walk that reads every row anyway.
        held = connection.execute(
            f"SELECT 1 FROM storage_object_refs WHERE +org_id=? AND held=1 "
            f"AND state IN ({marks}) LIMIT 1",
            (org_id, *sorted(LIVE_REF_STATES)),
        ).fetchone()
    except sqlite3.Error:
        _LOG.warning("Held storage references could not be read.", exc_info=True)
        return []
    return [{"code": HEALTH_ALERT, "severity": "warning"}] if held is not None else []
