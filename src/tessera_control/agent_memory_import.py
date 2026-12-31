"""Copy the memory that agent hosts mirrored into durable memory records.

Before records existed, the control database held an agent's memory only as
``agent.memory_written`` events (``agent_talk``): the newest event of an agent's key is its value.
``import_mirrored_memory`` makes one ``fact`` record of each such key. It is repeatable: a record
is found again by its ``legacy_key`` and its id is derived from that key, so a second run adds
nothing. It never changes an event, and it leaves alone a record that anyone has changed,
archived or deleted since it was imported.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime

MEMORY_EVENT = "agent.memory_written"
IMPORTER = "system:legacy-memory-import"


def legacy_key(agent: str | None, key: str) -> str:
    """One name for an agent's key. Neither an agent name nor a key can hold a colon."""
    return f"{agent or ''}:{key}"


def legacy_memory_id(org_id: str, project_id: str, name: str) -> str:
    digest = hashlib.sha256("\n".join((org_id, project_id, name)).encode()).hexdigest()
    return "memory_" + digest[:32]


def text_digest(text: str) -> tuple[str, int]:
    """The SHA-256 and the size in bytes of a record's body."""
    encoded = text.encode()
    return hashlib.sha256(encoded).hexdigest(), len(encoded)


def import_mirrored_memory(
    connection: sqlite3.Connection, *, org_id: str | None = None, project_id: str | None = None
) -> dict[str, int]:
    """Import every mirrored key (of one project, when given) in the caller's transaction."""
    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    counts = {"imported": 0, "refreshed": 0, "unchanged": 0}
    newest = connection.execute(
        "SELECT org_id, project_id, created_at, payload_json FROM events WHERE cursor IN ("
        "SELECT MAX(cursor) FROM events WHERE event_type=? "
        "AND (? IS NULL OR org_id=?) AND (? IS NULL OR project_id=?) "
        "GROUP BY org_id, project_id, json_extract(payload_json,'$.agent'), "
        "json_extract(payload_json,'$.key')) ORDER BY cursor",
        (MEMORY_EVENT, org_id, org_id, project_id, project_id),
    ).fetchall()
    for org, project, written_at, payload_json in newest:
        payload = json.loads(payload_json)
        name = legacy_key(payload["agent"], payload["key"])
        digest, size = text_digest(payload["value"])
        held = connection.execute(
            "SELECT memory_id, revision, body_sha256, body_bytes FROM agent_memory_records "
            "WHERE org_id=? AND project_id=? AND legacy_key=?",
            (org, project, name),
        ).fetchone()
        if held is None:
            memory_id, revision = legacy_memory_id(org, project, name), 1
            before = 0
            connection.execute(
                "INSERT INTO agent_memory_records (memory_id, org_id, project_id, kind, title, "
                "body, confidence, status, author_agent, run_id, revision, body_sha256, "
                "body_bytes, legacy_key, created_at, updated_at) "
                "VALUES (?,?,?,'fact',?,?,'unknown','active',?,?,1,?,?,?,?,?)",
                (
                    memory_id, org, project, payload["key"], payload["value"], payload["agent"],
                    payload.get("run_id"), digest, size, name, written_at, written_at,
                ),
            )  # fmt: skip
            counts["imported"] += 1
        else:
            memory_id, revision, before = held[0], held[1] + 1, held[3]
            changed_since = connection.execute(
                "SELECT 1 FROM agent_memory_revisions WHERE memory_id=? "
                "AND event_kind<>'imported' LIMIT 1",
                (memory_id,),
            ).fetchone()
            if changed_since is not None or held[2] == digest:
                counts["unchanged"] += 1
                continue
            connection.execute(
                "UPDATE agent_memory_records SET body=?, body_sha256=?, body_bytes=?, run_id=?, "
                "revision=?, updated_at=? WHERE memory_id=?",
                (
                    payload["value"], digest, size, payload.get("run_id"), revision, written_at,
                    memory_id,
                ),
            )  # fmt: skip
            counts["refreshed"] += 1
        connection.execute(
            "INSERT INTO agent_memory_revisions (memory_id, revision, org_id, project_id, "
            "event_kind, actor_id, actor_role, body_sha256, diff_summary_json, created_at) "
            "VALUES (?,?,?,?,'imported',?,'system',?,?,?)",
            (
                memory_id, revision, org, project, IMPORTER, digest,
                json.dumps({"fields": ["body"], "body_bytes": [before, size]}), now,
            ),
        )  # fmt: skip
    return counts


__all__ = [
    "IMPORTER",
    "import_mirrored_memory",
    "legacy_key",
    "legacy_memory_id",
    "text_digest",
]
