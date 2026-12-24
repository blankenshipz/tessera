"""``tessera db``: offline maintenance of the control database (the services must be stopped)."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from .cli_ux import add_examples, print_hint, state_hint


def _nonnegative(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a nonnegative integer") from None
    if number < 0:
        raise argparse.ArgumentTypeError("must be a nonnegative integer")
    return number


def add_db_commands(subcommands: argparse._SubParsersAction) -> None:
    database = subcommands.add_parser("db", help="offline control database maintenance")
    add_examples(
        database,
        "tessera db table-sizes --state-dir STATE_DIR --top 10",
        "tessera db compact --state-dir STATE_DIR --backup-root BACKUP_ROOT --dry-run",
        "tessera db checkpoint --state-dir STATE_DIR --dry-run",
    )
    actions = database.add_subparsers(dest="db_action", required=True)
    compact = actions.add_parser(
        "compact",
        help="rewrite the stopped control database without free pages, after a verified backup",
    )
    compact.add_argument("--state-dir", required=True, type=Path)
    compact.add_argument(
        "--backup-root",
        type=Path,
        help="where the pre-compaction backup goes (default: the retention policy's backup_root)",
    )
    compact.add_argument(
        "--min-free-bytes",
        type=_nonnegative,
        help="free space the state directory filesystem must have (default 8 GiB)",
    )
    compact.add_argument(
        "--dry-run", action="store_true", help="run the checks and print the plan; write nothing"
    )
    journal = actions.add_parser(
        "journal-mode",
        help="switch the stopped control database between wal and delete journal modes",
    )
    journal.add_argument("--state-dir", required=True, type=Path)
    journal.add_argument("--to", required=True, choices=("wal", "delete"), dest="journal_mode")
    journal.add_argument(
        "--dry-run", action="store_true", help="report the current mode and sidecars; write nothing"
    )
    checkpoint = actions.add_parser(
        "checkpoint",
        help="fold a leftover WAL into the stopped control database and remove its sidecar files",
    )
    checkpoint.add_argument("--state-dir", required=True, type=Path)
    checkpoint.add_argument(
        "--dry-run", action="store_true", help="report the current mode and sidecars; write nothing"
    )
    sizes = actions.add_parser(
        "table-sizes",
        help="read-only report of the bytes and rows each table and its indexes take "
        "(the service must be stopped; writes nothing)",
    )
    sizes.add_argument("--state-dir", required=True, type=Path)
    sizes.add_argument(
        "--top", type=_positive, help="show only the largest N tables (default: all)"
    )
    sizes.add_argument(
        "--max-seconds",
        type=_positive,
        default=900,
        help="stop the scan after this many seconds (default 900, at most 21600); it holds a "
        "read lock on a rollback-journal database while it runs",
    )
    trim = actions.add_parser(
        "trim-idempotency",
        help="replace finished routes' stored full-state idempotency responses with digest stubs "
        "(dry run unless --apply)",
    )
    trim.add_argument("--state-dir", required=True, type=Path)
    trim.add_argument(
        "--apply",
        action="store_true",
        help="rewrite the rows (services stopped; needs --backup); default is a dry run",
    )
    trim.add_argument(
        "--backup",
        type=Path,
        help="a fresh restorable backup bundle of this database, verified before any change",
    )
    trim.add_argument(
        "--max-backup-age-hours",
        type=_nonnegative,
        default=24,
        help="how old the --backup may be (default 24)",
    )
    trim.add_argument(
        "--batch-bytes",
        type=_nonnegative,
        default=256 << 20,
        help="stored response bytes rewritten per transaction (default 256 MiB)",
    )


def _positive(value: str) -> int:
    number = _nonnegative(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def run_db(arguments: argparse.Namespace) -> int:
    if arguments.db_action in ("journal-mode", "checkpoint"):
        return _run_journal(arguments)
    from .db_compact import compact_state
    from .store import StoreError

    if arguments.db_action == "table-sizes":
        from .db_table_sizes import table_sizes

        try:
            report = table_sizes(
                arguments.state_dir, top=arguments.top, max_seconds=arguments.max_seconds
            )
        except (StoreError, sqlite3.Error, OSError) as error:
            print(f"db table-sizes failed: {error}", file=sys.stderr)
            print_hint(state_hint(arguments.state_dir))
            return 1
        print(json.dumps(report, sort_keys=True, indent=1))
        return 0
    if arguments.db_action == "trim-idempotency":
        return _run_trim(arguments)

    try:
        result = compact_state(
            arguments.state_dir,
            backup_root=arguments.backup_root,
            min_free_bytes=arguments.min_free_bytes,
            dry_run=arguments.dry_run,
        )
    except (StoreError, sqlite3.Error, OSError) as error:
        print(f"db compact failed: {error}", file=sys.stderr)
        print_hint(state_hint(arguments.state_dir))
        return 1
    print(json.dumps(result, sort_keys=True, indent=1))
    if result.get("receipt_written") is False:
        print("db compact: compaction completed; receipt not written", file=sys.stderr)
    return 0


def _run_journal(arguments: argparse.Namespace) -> int:
    from .db_journal import switch_journal_mode
    from .store import StoreError

    action = arguments.db_action
    target = getattr(arguments, "journal_mode", None)
    try:
        result = switch_journal_mode(arguments.state_dir, target, dry_run=arguments.dry_run)
    except (StoreError, sqlite3.Error, OSError) as error:
        print(f"db {action} failed: {error}", file=sys.stderr)
        print_hint(state_hint(arguments.state_dir))
        return 1
    print(json.dumps(result, sort_keys=True, indent=1))
    if result.get("receipt_written") is False:
        print(f"db {action}: completed; receipt not written", file=sys.stderr)
    if result.get("clean") is False:
        print(
            f"db {action}: sidecar files remain next to the database; another process opened "
            "it during the run. Stop it and run `tessera db checkpoint`.",
            file=sys.stderr,
        )
        return 1
    return 0


def _run_trim(arguments: argparse.Namespace) -> int:
    from datetime import timedelta

    from .db_idempotency_trim import trim_idempotency
    from .store import StoreError

    try:
        result = trim_idempotency(
            arguments.state_dir,
            apply=arguments.apply,
            backup=arguments.backup,
            max_backup_age=timedelta(hours=arguments.max_backup_age_hours),
            batch_bytes=arguments.batch_bytes,
        )
    except (StoreError, sqlite3.Error, OSError) as error:
        print(f"db trim-idempotency failed: {error}", file=sys.stderr)
        print_hint(state_hint(arguments.state_dir))
        return 1
    print(json.dumps(result, sort_keys=True, indent=1))
    return 0
