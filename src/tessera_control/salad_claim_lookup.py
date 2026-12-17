"""Index that finds a Salad proxy claim by its nonce without scanning every claim event.

Every claim and every use-time recheck in ``claim_proxy`` (and the trusted server's provider
receipt and claim-refusal lookups) asks whether a ``salad_proxy.claim`` event carries a given
nonce with ``json_extract(payload_json,'$.nonce')``. ``events_by_type_cursor`` only narrows
that to the event type, so a new nonce (absent) and a recheck (its match is the newest row)
both read every claim ever written, inside control's write lock. A partial index on the
extracted nonce makes the lookup a seek. Queries are unchanged; an index never changes what
they return.

Idempotent: used for a fresh database and by the schema 98 migration.
"""

from __future__ import annotations

import sqlite3

# The expression must match existing queries exactly (no space after the comma) so
# SQLite will choose this index.
SALAD_CLAIM_NONCE_INDEX_NAME = "events_salad_proxy_claim_by_nonce"
SALAD_CLAIM_NONCE_SQL = (
    "SELECT 1 FROM events WHERE event_type='salad_proxy.claim' "
    "AND json_extract(payload_json,'$.nonce')=?"
)
SALAD_CLAIM_NONCE_INDEXES = (
    "CREATE INDEX IF NOT EXISTS events_salad_proxy_claim_by_nonce "
    "ON events(json_extract(payload_json,'$.nonce')) "
    "WHERE event_type='salad_proxy.claim'",
)


def create_salad_claim_nonce_indexes(connection: sqlite3.Connection) -> None:
    for statement in SALAD_CLAIM_NONCE_INDEXES:
        connection.execute(statement)
