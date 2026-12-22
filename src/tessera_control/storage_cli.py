"""``tessera storage``: operator commands for platform storage references.

* ``backends``: the bucket profiles and class placement, without endpoints, buckets,
  prefixes or credential values;
* ``verify-refs``: check every live reference against its backend (``--level sha256`` is a
  hashed read, ``head`` a metadata check). This is the post-restore gate: a restore itself
  never touches the network and leaves references ``held``; ``--release-held`` (sha256 only)
  releases them when every reference verified, so a licence's deletion can proceed.
  Exit code 1 and the opaque ids of any missing or mismatched reference when it fails.
* ``reconcile --profile ID``: a dry run comparing references with the backend listing
  (missing, size mismatch, orphan objects, unconfirmed failed publishes). It changes nothing;
  exit 1 when not clean. ``--settle-uncertain`` first resolves the unconfirmed publishes and
  stale open uploads, deleting what they left behind (never a published object).
* ``place-stage-outputs``: copy succeeded stage outputs to the ``artifact_large`` profile and
  read each back hashed (``stage_output_storage``). Unconfigured prints ``configured: false``
  and exits 0 with no request; exit 1 on any ``failed``, ``readback_failed`` or
  ``local_corrupt`` outcome. Licensed outputs stay local (``held_local``).
* ``placement-run``: the same placement as one bounded, locked run for a timer, with a
  persisted cursor and a private receipt (``storage_placement_run``). Unconfigured exits 0
  with ``configured: false``; exit 1 on a failing outcome or a stopped run.
* ``stage-outputs``: read-only status per output (``local_only``, ``held_local_licensed``,
  ``placed``, ``verified``, ``degraded``); opens no backend.
* ``preflight --profile ID [--presign]``: the opt-in bounded probe of one bucket profile
  (``storage_preflight``) with a synthetic canary it always deletes; exit 1 when a step fails.

Only ``place-stage-outputs``, ``placement-run``, ``preflight`` and ``reconcile
--settle-uncertain`` change a bucket, and only when run. Nothing here schedules anything: a
timer is the operator's to enable. Output is built from closed vocabularies: never an
endpoint, bucket, key, credential or presigned URL.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from .project_artifacts import ProjectArtifactStorageError
from .storage_backends import BackendRegistry, StorageBackendConfigError, describe_backends
from .storage_refs import StorageRefError, require_references_restorable, verify_remote_references
from .store import DATABASE_NAME, LOCAL_ORG_ID, _connect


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
    reconcile.add_argument(
        "--settle-uncertain",
        action="store_true",
        help="first resolve failed or stale publishes whose object may still be on the backend",
    )
    place = actions.add_parser(
        "place-stage-outputs", help="copy succeeded stage outputs to the artifact_large profile"
    )
    place.add_argument("--state-dir", required=True, type=Path)
    place.add_argument("--org", default=LOCAL_ORG_ID)
    place.add_argument("--project")
    place.add_argument("--campaign")
    place.add_argument("--limit", type=int, default=50)
    place.add_argument("--cursor")
    place.add_argument("--verify", choices=["head", "sha256"], default="sha256")
    place.add_argument("--dry-run", action="store_true")
    scheduled = actions.add_parser(
        "placement-run", help="one bounded, locked placement run with a receipt (for a timer)"
    )
    scheduled.add_argument("--state-dir", required=True, type=Path)
    scheduled.add_argument("--org", default=LOCAL_ORG_ID)
    scheduled.add_argument("--limit", type=int, default=50, help="attempts per batch")
    scheduled.add_argument("--max-batches", type=int, default=20)
    status = actions.add_parser("stage-outputs", help="read-only placement status of outputs")
    status.add_argument("--state-dir", required=True, type=Path)
    status.add_argument("--org", default=LOCAL_ORG_ID)
    status.add_argument("--project")
    status.add_argument("--campaign")
    preflight = actions.add_parser(
        "preflight", help="opt-in network probe of one bucket profile (synthetic canary)"
    )
    preflight.add_argument("--state-dir", required=True, type=Path)
    preflight.add_argument("--profile", required=True)
    preflight.add_argument("--presign", action="store_true")


def run(arguments: argparse.Namespace, *, registry: BackendRegistry | None = None) -> int:
    state = Path(arguments.state_dir)
    try:
        if arguments.storage_action == "stage-outputs":
            from .stage_output_storage import stage_output_status

            report = stage_output_status(
                state,
                org_id=arguments.org,
                project_id=arguments.project,
                campaign_id=arguments.campaign,
            )
            print(json.dumps(report, indent=2, sort_keys=True))
            return 0
        if arguments.storage_action == "place-stage-outputs":
            from .stage_output_storage import place_stage_outputs, report_failed

            try:
                result = place_stage_outputs(
                    state,
                    org_id=arguments.org,
                    project_id=arguments.project,
                    campaign_id=arguments.campaign,
                    limit=arguments.limit,
                    verify=arguments.verify,
                    registry=registry,
                    dry_run=arguments.dry_run,
                    cursor=arguments.cursor,
                )
            except ValueError as error:
                print(str(error)[:200], file=sys.stderr)
                return 2
            print(json.dumps(result, indent=2, sort_keys=True))
            return 1 if report_failed(result) else 0
        if arguments.storage_action == "placement-run":
            from .storage_placement_run import placement_run

            try:
                receipt = placement_run(
                    state,
                    org_id=arguments.org,
                    limit=arguments.limit,
                    max_batches=arguments.max_batches,
                    registry=registry,
                )
            except ValueError as error:
                print(str(error)[:200], file=sys.stderr)
                return 2
            print(json.dumps(receipt, indent=2, sort_keys=True))
            return receipt["exit_code"]
        registry = registry or BackendRegistry(state)
        if arguments.storage_action == "preflight":
            from .storage_preflight import run_preflight

            result = run_preflight(registry, arguments.profile, presign=arguments.presign)
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0 if result["ok"] else 1
        if arguments.storage_action == "backends":
            print(json.dumps(describe_backends(registry.config), indent=2, sort_keys=True))
            return 0
        if arguments.storage_action == "reconcile":
            from .storage_jobs import reconcile_dry_run, settle_uncertain

            settled = None
            if arguments.settle_uncertain:
                settled = settle_uncertain(state, registry, arguments.profile)
            connection = _connect(state / DATABASE_NAME)
            try:
                result = reconcile_dry_run(connection, registry, arguments.profile)
            finally:
                connection.close()
            document = result.to_json()
            if settled is not None:
                document.update(dry_run=False, settled=settled)
            print(json.dumps(document, indent=2, sort_keys=True))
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
    except sqlite3.Error as error:
        # Fixed text: a busy, locked or uninitialised control database.
        print(
            f"storage: the control database is not usable ({type(error).__name__})", file=sys.stderr
        )
        return 1
