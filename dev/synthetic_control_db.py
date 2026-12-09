"""Build a synthetic control database for SQLite lock-contention measurements.

The database uses the platform's own schema: a fresh state directory is created with
``initialize_state`` and checked with ``migrate_state`` against ``LATEST_SCHEMA_VERSION``.
It then holds one synthetic project, a few campaigns and an ``events`` table filled to
``--target-gb`` with event rows whose payloads resemble real ones. About a third are
``remote_execution.state`` events, so ``json_extract(payload_json,'$.id')`` lookups and the
route latest-state index work on realistic data.

All content is synthetic. It is never a copy of a real deployment and contains no credentials
apart from the throwaway owner header that ``initialize_state`` always writes.

The build is resumable after a clean stop: run the same command again and it continues from
the current size until it reaches the target. Rows are inserted in large batches with
``journal_mode=OFF`` and ``synchronous=OFF``. That is unsafe for real state, but acceptable
here because the data can always be rebuilt. An interrupt or crash in the middle of a batch
can corrupt the file, so a ``.build-in-progress`` flag is written before the bulk insert and
removed after a clean finish. A resume that finds the flag runs ``PRAGMA quick_check`` first
and refuses a damaged file; rebuild it from scratch after a crash. The database is returned
to ``journal_mode=DELETE`` at the end, the same mode production uses today.

Usage::

    .venv/bin/python dev/synthetic_control_db.py --state-dir /path/to/lab/syn --target-gb 0.2
"""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
import sys
import time
from pathlib import Path

from tessera_control.migrations import LATEST_SCHEMA_VERSION
from tessera_control.store import (
    DATABASE_NAME,
    LOCAL_ORG_ID,
    _connect,
    initialize_state,
    migrate_state,
    utc_now,
)

LAB_MARKER = ".contention-lab"
IN_PROGRESS = ".build-in-progress"
PROJECT_ID = "project_synthetic_lab"
CAMPAIGN_COUNT = 40
ROUTE_COUNT = 5000
STATES = ("pending", "dispatched", "running", "running", "running", "succeeded", "failed")
OTHER_TYPES = (
    "campaign.tick",
    "campaign.stage_progress",
    "task.updated",
    "remote_execution.heartbeat",
    "campaign.measurement",
    "lease.renewed",
)


def campaign_id(index: int) -> str:
    return f"campaign_syn_{index:04d}"


def route_id(index: int) -> str:
    return f"route_syn_{index:06d}"


def _padding(rng: random.Random, low: int, high: int) -> str:
    return "".join(rng.choices("abcdefghijklmnopqrstuvwxyz0123456789 ", k=rng.randint(low, high)))


def _payload(rng: random.Random, cursor: int, event_type: str) -> str:
    camp = campaign_id(rng.randrange(CAMPAIGN_COUNT))
    if event_type == "remote_execution.state":
        rid = route_id(rng.randrange(ROUTE_COUNT))
        body = {
            "id": rid,
            "project_id": PROJECT_ID,
            "task_id": f"task_syn_{rng.randrange(2000):05d}",
            "revision": rng.randrange(1, 40),
            "state": rng.choice(STATES),
            "campaign_id": camp,
            "attempt_id": f"attempt_syn_{rng.randrange(20000):06d}",
            "provider": "salad",
            "worker_id": f"worker_syn_{rng.randrange(64):03d}",
            "observed_at": utc_now(),
            "sequence": cursor,
            "receipt": {
                "status": rng.choice(("pending", "passed", "unknown")),
                "bytes": rng.randrange(1 << 30),
            },
            "detail": _padding(rng, 200, 900),
        }
    else:
        body = {
            "campaign_id": camp,
            "stage": f"stage_{rng.randrange(8)}",
            "attempt": rng.randrange(1, 6),
            "metrics": {f"m{i}": rng.random() for i in range(rng.randrange(2, 12))},
            "note": _padding(rng, 100, 1200),
        }
    return json.dumps(body, separators=(",", ":"))


def _seed_fixtures(connection: sqlite3.Connection) -> None:
    principal = connection.execute(
        "SELECT id FROM principals ORDER BY created_at LIMIT 1"
    ).fetchone()[0]
    now = utc_now()
    connection.execute("BEGIN IMMEDIATE")
    connection.execute(
        "INSERT OR IGNORE INTO projects (id, org_id, name, created_at) VALUES (?, ?, ?, ?)",
        (PROJECT_ID, LOCAL_ORG_ID, "Synthetic contention lab", now),
    )
    for index in range(CAMPAIGN_COUNT):
        spec = json.dumps({"synthetic": True, "index": index}, sort_keys=True)
        connection.execute(
            """INSERT OR IGNORE INTO campaigns (id, org_id, project_id, spec_json, spec_digest,
            status, budget_cap_cents, revision, submitted_by_principal_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'running', 1000, 1, ?, ?, ?)""",
            (campaign_id(index), LOCAL_ORG_ID, PROJECT_ID, spec, "0" * 64, principal, now, now),
        )
    connection.execute("COMMIT")


def _size_bytes(connection: sqlite3.Connection) -> int:
    pages = connection.execute("PRAGMA page_count").fetchone()[0]
    return pages * connection.execute("PRAGMA page_size").fetchone()[0]


def build(state_dir: Path, target_gb: float, batch_rows: int = 20000, quiet: bool = False) -> dict:
    state_dir = state_dir.expanduser().resolve()
    database_path = state_dir / DATABASE_NAME
    marker = state_dir / LAB_MARKER
    if state_dir.exists():
        if not marker.is_file():
            raise SystemExit(
                f"{state_dir} exists but is not a synthetic lab directory "
                f"(no {LAB_MARKER}); refusing."
            )
    else:
        initialize_state(state_dir)
        marker.write_text(json.dumps({"synthetic": True, "created_at": utc_now()}) + "\n")
    version = migrate_state(state_dir)
    if version != LATEST_SCHEMA_VERSION:
        raise SystemExit(f"schema version {version} != latest {LATEST_SCHEMA_VERSION}")

    in_progress = state_dir / IN_PROGRESS
    connection = _connect(database_path)
    try:
        if in_progress.exists():
            check = [row[0] for row in connection.execute("PRAGMA quick_check")]
            if check != ["ok"]:
                raise SystemExit(
                    f"{database_path} failed quick_check after an unclean stop "
                    f"({'; '.join(check[:3])}); delete the lab directory and rebuild."
                )
        _seed_fixtures(connection)
        principal = connection.execute(
            "SELECT id FROM principals ORDER BY created_at LIMIT 1"
        ).fetchone()[0]
        in_progress.write_text(utc_now() + "\n")
        connection.execute("PRAGMA journal_mode=OFF")
        connection.execute("PRAGMA synchronous=OFF")
        connection.execute("PRAGMA cache_size=-262144")
        target = int(target_gb * (1 << 30))
        start = time.monotonic()
        start_size = _size_bytes(connection)
        rng = random.Random(start_size)
        inserted = 0
        while _size_bytes(connection) < target:
            first = (connection.execute("SELECT max(cursor) FROM events").fetchone()[0] or 0) + 1
            rows = []
            for offset in range(batch_rows):
                cursor = first + offset
                event_type = (
                    "remote_execution.state" if rng.random() < 0.35 else rng.choice(OTHER_TYPES)
                )
                rows.append(
                    (
                        LOCAL_ORG_ID,
                        PROJECT_ID,
                        event_type,
                        cursor,
                        principal,
                        utc_now(),
                        _payload(rng, cursor, event_type),
                    )
                )
            connection.execute("BEGIN")
            connection.executemany(
                """INSERT INTO events (org_id, project_id, task_id, event_type, resource_revision,
                actor_principal_id, created_at, correlation_id, causation_id, payload_json)
                VALUES (?, ?, NULL, ?, ?, ?, ?, NULL, NULL, ?)""",
                rows,
            )
            connection.execute("COMMIT")
            inserted += len(rows)
            if not quiet:
                size = _size_bytes(connection)
                print(
                    f"\r{size / (1 << 20):9.1f} MiB / {target / (1 << 20):.1f} MiB "
                    f"({inserted} rows, {time.monotonic() - start:.0f} s)",
                    end="",
                    file=sys.stderr,
                    flush=True,
                )
        if not quiet:
            print(file=sys.stderr)
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA journal_mode=DELETE")
        in_progress.unlink()
        result = {
            "database": str(database_path),
            "schema_version": version,
            "size_bytes": _size_bytes(connection),
            "events": connection.execute("SELECT max(cursor) FROM events").fetchone()[0] or 0,
            "inserted": inserted,
            "seconds": round(time.monotonic() - start, 1),
        }
    finally:
        connection.close()
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--target-gb", type=float, required=True)
    parser.add_argument("--batch-rows", type=int, default=20000)
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)
    print(json.dumps(build(args.state_dir, args.target_gb, args.batch_rows, args.quiet), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
