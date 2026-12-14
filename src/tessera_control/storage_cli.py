"""``tessera storage``: operator commands for platform storage references.

* ``backends``: the bucket profiles and class placement, without endpoints, buckets,
  prefixes or credential values;
* ``verify-refs``: check every live reference against its backend (``--level sha256`` is a
  hashed read, ``head`` a metadata check). This is the post-restore gate: a restore itself
  never touches the network and leaves references ``held``; ``--release-held`` (sha256 only)
  releases them when every reference verified, so a licence's deletion can proceed.
  Exit code 1 and the opaque ids of any missing or mismatched reference when it fails.
* ``reconcile --profile ID``: a dry run comparing references with the backend listing
  (missing, size mismatch, orphan objects). It changes nothing; exit 1 when not clean.

Nothing here writes to a bucket or schedules anything.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .project_artifacts import ProjectArtifactStorageError
from .storage_backends import BackendRegistry, StorageBackendConfigError, describe_backends
from .storage_refs import StorageRefError, require_references_restorable, verify_remote_references
from .store import DATABASE_NAME, _connect


def add_parser(subcommands) -> None:
    storage = subcommands.add_parser("storage", help="platform storage references")
    actions = storage.add_subparsers(dest="storage_action", required=True)
    backends = actions.add_parser("backends", help="list bucket profiles (no private details)")
    backends.add_argument("--state-dir", required=True, type=Path)
    verify = actions.add_parser("verify-refs", help="verify live references against backends")
    verify.add_argument("--state-dir", required=True, type=Path)
    verify.add_argument("--level", choices=["head", "sha256"], default="sha256")
    verify.add_argument(
        "--release-held",
        action="store_true",
        help="after a restore: release held references once every one verified (sha256)",
    )
    reconcile = actions.add_parser("reconcile", help="dry run: references vs backend listing")
    reconcile.add_argument("--state-dir", required=True, type=Path)
    reconcile.add_argument("--profile", required=True)


def run(arguments: argparse.Namespace, *, registry: BackendRegistry | None = None) -> int:
    state = Path(arguments.state_dir)
    try:
        registry = registry or BackendRegistry(state)
        if arguments.storage_action == "backends":
            print(json.dumps(describe_backends(registry.config), indent=2, sort_keys=True))
            return 0
        if arguments.storage_action == "reconcile":
            from .storage_jobs import reconcile_dry_run

            connection = _connect(state / DATABASE_NAME)
            try:
                result = reconcile_dry_run(connection, registry, arguments.profile)
            finally:
                connection.close()
            print(json.dumps(result.to_json(), indent=2, sort_keys=True))
            return 0 if result.ok else 1
        if arguments.release_held and arguments.level != "sha256":
            print("--release-held needs --level sha256", file=sys.stderr)
            return 2
        connection = _connect(state / DATABASE_NAME)
        try:
            report = verify_remote_references(
                connection, registry, level=arguments.level, release_held=arguments.release_held
            )
        finally:
            connection.close()
        print(json.dumps(report.to_json(), indent=2, sort_keys=True))
        require_references_restorable(report)
        return 0
    except (StorageBackendConfigError, StorageRefError, ProjectArtifactStorageError) as error:
        print(str(error)[:500], file=sys.stderr)
        return 1
