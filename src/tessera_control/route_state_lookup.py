"""Index that finds each route's latest remote_execution.state without scanning the event type.

The stuck-campaign scan (and other route-state readers) looked up the latest state of a
route with ``json_extract(payload_json,'$.id')`` on every ``remote_execution.state`` row.
``events_by_type_cursor`` only narrows that scan to the event type, so each unknown route
walked every state event. A partial index on the extracted route id and cursor makes the
lookup an index seek. Queries are unchanged; an index never changes what they return.

Idempotent: used for a fresh database and by the schema 94 migration.
"""

from __future__ import annotations

import sqlite3

# The expression must match existing queries exactly (no space after the comma) so
# SQLite will choose this index.
ROUTE_LATEST_STATE_INDEX_NAME = "events_remote_execution_state_by_route_cursor"
ROUTE_LATEST_STATE_SQL = (
    "SELECT payload_json FROM events WHERE event_type='remote_execution.state' "
    "AND json_extract(payload_json,'$.id')=? ORDER BY cursor DESC LIMIT 1"
)
ROUTE_LATEST_STATE_INDEXES = (
    "CREATE INDEX IF NOT EXISTS events_remote_execution_state_by_route_cursor "
    "ON events(json_extract(payload_json,'$.id'), cursor) "
    "WHERE event_type='remote_execution.state'",
)


def create_route_latest_state_indexes(connection: sqlite3.Connection) -> None:
    for statement in ROUTE_LATEST_STATE_INDEXES:
        connection.execute(statement)
