# ADR 0252: Indexed lookup of each route's latest remote-execution state

## Status

Accepted. Follows ADR 0190 (indexed event-type and cursor lookups) and ADR 0251 (the
stuck-campaign scan computes unknown-route holders once per pass, in short reads). Schema 94.
Weakens no fail-closed bound.

## Context

After ADR 0251, the stuck-campaign scan no longer holds one long read transaction and no
longer repeats the unknown-route holder work once per campaign and worker. Each remaining
holder still looks up that route's latest `remote_execution.state` with
`json_extract(payload_json,'$.id')`. The existing `events_by_type_cursor` index only narrows
the scan to that event type, so each unknown route still walks every state event. On a live
control database that leftover lookup was the remaining multi-second hold in each scan pass
(on the order of 20 seconds), during which other control requests could wait and return 503.

The query does not change what it returns: the newest `remote_execution.state` payload for
that route id, or nothing. A missing or unreadable state still fails closed (the route end is
not confirmed, so the slot stays held).

## Decision

Add a partial index on the same expression the lookups already use:

```sql
CREATE INDEX IF NOT EXISTS events_remote_execution_state_by_route_cursor
ON events(json_extract(payload_json,'$.id'), cursor)
WHERE event_type='remote_execution.state'
```

Create it on a fresh database and through an additive, idempotent schema 94 migration (reserved
migration 120). Queries stay as they are; SQLite uses the index for a seek of one route's
latest cursor. Do not switch the journal mode in this change.

## Consequences

- Each per-route latest-state lookup is an index seek instead of a scan of every
  `remote_execution.state` row. Other readers that use the same event type, extract, and
  newest-cursor order benefit without a behaviour change.
- Installing the index on an existing database is a one-time migration cost proportional to
  the number of route-state events; after that, writes of those events maintain the index.
- If another change already owns schema 94 when this branch merges, raise
  `ROUTE_LATEST_STATE_INDEX_SCHEMA_VERSION`, `LATEST_SCHEMA_VERSION`, and the fresh-database
  `schema_meta` insert together.
- This does not address other unindexed `json_extract` scans, daily-sweep leftovers, or a
  journal-mode change.

## Not done here

Other event-type lookups that extract a different payload field; wiring of later operator
tools; widening of an unrelated timing-test bound.
