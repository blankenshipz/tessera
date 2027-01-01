"""``tessera deploy-upgrade``: the checked upgrade command (ADR 0099)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import deploy_check
from .deploy_upgrade_plan import MIN_KEEP_AUTO_BACKUPS


def _keep_count(value: str) -> int:
    count = int(value)
    if count < MIN_KEEP_AUTO_BACKUPS:
        raise argparse.ArgumentTypeError(f"must be at least {MIN_KEEP_AUTO_BACKUPS}")
    return count


def add_parser(subcommands: argparse._SubParsersAction) -> None:
    command = subcommands.add_parser(
        "deploy-upgrade",
        help="preflight, capped backup, migrate, ordered restart, health, smoke, receipt",
        description=(
            "Reads an operator plan (tessera.deploy-upgrade-plan.v1). By default it only reports "
            "what it would do after running the preflight; pass --execute to stop services, back "
            "up, migrate, restart in order, wait for health, run the smoke and write a receipt."
        ),
    )
    command.add_argument("--plan", type=Path, required=True, help="absolute, owner-only plan file")
    command.add_argument(
        "--execute", action="store_true", help="make the changes (default is a dry run)"
    )
    command.add_argument("--report-file", type=Path, help="also write the receipt JSON here")
    command.add_argument("--format", choices=("text", "json"), default="text")
    command.add_argument(
        "--allow-executing-salad",
        action="store_true",
        help=(
            "upgrade even while a Salad attempt is executing (its run is lost and the "
            "attempt ends unknown; default: refuse)"
        ),
    )
    command.add_argument(
        "--allow-lease-lapse",
        action="store_true",
        help=(
            "upgrade even though an active execution lease would expire within the plan's "
            "expected_downtime_seconds (the attempt's lease lapses and it is requeued; "
            "default: refuse)"
        ),
    )
    backup_mode = command.add_mutually_exclusive_group()
    backup_mode.add_argument(
        "--full-backup",
        action="store_true",
        help=(
            "copy the whole database even when the plan's backup_mode is auto (the default "
            "backup_mode is full)"
        ),
    )
    backup_mode.add_argument(
        "--auto-backup",
        action="store_true",
        help=(
            "for this run, take a lightweight checkpoint instead of the copy when no migration "
            "runs and a verified scheduled backup is at most scheduled_backup_max_age_hours "
            "old (default 26); otherwise the full backup (ADR 0297)"
        ),
    )
    command.add_argument(
        "--keep-auto-backups",
        type=_keep_count,
        metavar="N",
        help=(
            "after a healthy upgrade, keep the newest N verified full automatic backups "
            "and remove older automatic ones (at least 2; default: the plan's "
            "keep_auto_backups, 2). Other backups are never removed"
        ),
    )
    command.add_argument(
        "--resume-from",
        metavar="STEP",
        help=(
            "continue an interrupted --execute run from the step it failed at (a step name "
            "from the plan: config-fixes, install-venvs, switch-release, refresh-source-pin, "
            "restart:<service>, health:<service>, verify-services or smoke); needs --execute "
            "and --receipt. "
            "Refused when the receipt's target commit, release or schema does not match, or the "
            "step was already passed or would skip the failed one"
        ),
    )
    command.add_argument(
        "--receipt",
        type=Path,
        help="with --resume-from: the interrupted run's receipt (in the plan's receipt_dir)",
    )


def add_rollback_parser(subcommands: argparse._SubParsersAction) -> None:
    command = subcommands.add_parser(
        "deploy-rollback",
        help="put the pre-migration snapshot named by a deploy-upgrade receipt back",
        description=(
            "Verifies the receipt and snapshot digests, refuses while a plan service is healthy "
            "or the database is locked, restores the snapshot and the rewritten configs, and "
            "writes a rollback receipt. It starts no service."
        ),
    )
    command.add_argument("--plan", type=Path, required=True, help="the same plan file")
    command.add_argument("--receipt", type=Path, required=True, help="the deploy receipt")


def run_rollback(arguments: argparse.Namespace) -> int:
    from . import deploy_upgrade
    from .deploy_upgrade_plan import PlanError, load_plan

    try:
        plan = load_plan(arguments.plan)
        document = deploy_upgrade.rollback(plan, arguments.receipt)
    except (PlanError, deploy_upgrade.RollbackRefused) as error:
        print(f"deploy-rollback: {error}", file=sys.stderr)
        return 2
    except OSError as error:
        print(f"deploy-rollback: failed ({type(error).__name__})", file=sys.stderr)
        return 1
    print(json.dumps(document, sort_keys=True, indent=2))
    return 0


def _text(document: dict) -> str:
    lines = [f"{document['mode']}: {document['result']}"]
    for step in document["steps"]:
        mark = "ok  " if step["ok"] else "FAIL"
        lines.append(f"[{mark}] {step['step']}: {step['detail']} ({step['seconds']}s)")
    for planned in document.get("planned", []):
        lines.append(f"  would: {planned}")
    if pruned := document.get("backup_retention", {}).get("pruned"):
        lines.append("pruned older automatic backups: " + ", ".join(r["name"] for r in pruned))
    for warning in document.get("warnings", []):
        lines.append(f"warning: {warning}")
    if document.get("failed_step"):
        lines.append(f"failed at: {document['failed_step']}")
        if document.get("backup"):
            lines.append(f"backup to restore from: {document['backup']['name']}")
            lines.append("roll back with: tessera deploy-rollback --plan PLAN --receipt RECEIPT")
    lines.append(f"duration: {document['duration_seconds']}s")
    return "\n".join(lines)


def run(arguments: argparse.Namespace) -> int:
    from . import deploy_upgrade
    from .deploy_upgrade_plan import SUCCESS_RESULTS, PlanError, load_plan

    try:
        plan = load_plan(arguments.plan)
    except PlanError as error:
        print(f"deploy-upgrade: {error}", file=sys.stderr)
        return 2
    resume_from = getattr(arguments, "resume_from", None)
    receipt = getattr(arguments, "receipt", None)
    if resume_from is not None and (not arguments.execute or receipt is None):
        print("deploy-upgrade: --resume-from needs --execute and --receipt.", file=sys.stderr)
        return 2
    if resume_from is None and receipt is not None:
        print("deploy-upgrade: --receipt is used only with --resume-from.", file=sys.stderr)
        return 2
    try:
        if resume_from is not None:
            document = deploy_upgrade.resume_upgrade(
                plan,
                receipt,
                resume_from,
                keep_auto_backups=getattr(arguments, "keep_auto_backups", None),
            )
        else:
            document = deploy_upgrade.run_upgrade(
                plan,
                execute=arguments.execute,
                allow_executing_salad=getattr(arguments, "allow_executing_salad", False),
                allow_lease_lapse=getattr(arguments, "allow_lease_lapse", False),
                full_backup=getattr(arguments, "full_backup", False),
                auto_backup=getattr(arguments, "auto_backup", False),
                keep_auto_backups=getattr(arguments, "keep_auto_backups", None),
            )
        if arguments.execute:
            deploy_upgrade.write_receipt(plan, document)
        if arguments.report_file is not None:
            if not arguments.report_file.is_absolute():
                raise ValueError("--report-file must be an absolute path.")
            deploy_check.write_private_json(arguments.report_file, document)
    except (ValueError, OSError) as error:
        print(f"deploy-upgrade: {error}", file=sys.stderr)
        return 2
    print(
        json.dumps(document, sort_keys=True, indent=2)
        if arguments.format == "json"
        else _text(document)
    )
    return 0 if document["result"] in SUCCESS_RESULTS else 1
