"""Retention of the automatic backups in a deploy-upgrade plan's backup directory.

After an upgrade whose smoke step passed, ``tessera deploy-upgrade`` keeps the newest ``keep``
verified full automatic backups (never fewer than ``MIN_KEEP_AUTO_BACKUPS``) and removes the
older ones with their config copies.

Only a *full* bundle counts, once per backup id however many copies there are. A pre-migration
snapshot holds the database without the artifact objects, so it never stands in for one. The
newest snapshot stays as the rollback point; older ones go only while the minimum of full
bundles holds. The backup of the current deploy always stays.

*The storage retention policy* wins when its ``backup_root`` is this directory: the floor is at
least its ``backup_keep_last`` and ``backup_min_restorable``, a scheduled backup goes only when
the policy prunes on its own (``prune_enabled``) and its plan selects it, and any backup that
plan keeps for a stated reason (a rollback point, the transition floor, a daily one) stays. So
does every full bundle of an older schema and every backup the plan does not list: the plan's
strict floor only reports older-schema bundles, it never selects them. A backup that fails its
check is left to the policy, which quarantines it. Disk pressure is left to the policy's own
pass. A policy that cannot be read stops the pruning.

*Automatic* is decided by the name alone: ``backup-<stamp>`` (this command) and
``backup-auto-<stamp>`` (the scheduled backup). Every other name is left alone and listed as
skipped: an operator's own backups, the backups of extra state directories
(``backup-extra<N>-<stamp>``), staging directories. So are symlinks, checkpoints (a record, not a
copy) and directories without a manifest.

*Verified restorable* is the storage retention policy's own check, always a full read: restore's
validation for a ``tessera backup`` bundle, the rollback integrity check for an intact bundle of
an older schema, and size, digest, ``quick_check`` and schema version for a pre-migration
snapshot. A backup that fails never counts. Without a governing policy it is removed only while
the minimum of full bundles holds without it, and only when its content is definitely wrong and
nothing changed in it for a day; one that could merely not be read is kept.

Before each removal the full bundles that fill the floor are re-checked by manifest and on-disk
identity (one that changed within the pass is read in full again), and the backup itself must
still be the one that was examined. An error stops or skips the removal and is reported,
never raised.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from . import storage_retention_backups as backups
from .deploy_upgrade_plan import MIN_KEEP_AUTO_BACKUPS
from .storage_retention_models import AUTO_PREFIX, Candidate, RetentionPolicy, prune_enabled
from .storage_retention_pacing import deleting_marker, verification_pass

_AUTOMATIC = re.compile(r"backup-(?:auto-)?([0-9]{8}T[0-9]{6}Z)")
_EXTRA = re.compile(r"backup-extra[0-9]+-[0-9]{8}T[0-9]{6}Z")


def require_keep(value: Any) -> int:
    """``value`` when it is a usable number of backups to keep; raises ``ValueError``."""
    if type(value) is not int or value < MIN_KEEP_AUTO_BACKUPS:
        raise ValueError(
            f"The number of automatic backups to keep must be at least {MIN_KEEP_AUTO_BACKUPS}."
        )
    return value


def apply_retention(
    backup_dir: Path,
    state_dir: Path,
    keep: int,
    *,
    execute: bool,
    own_backup: str | None = None,
    expect_new: Literal["full", "snapshot"] | None = None,
) -> dict[str, Any]:
    """Prune ``backup_dir`` (or, without ``execute``, only report) and return the receipt block.

    ``own_backup`` is the backup of the current deploy: it is never removed. ``expect_new`` is
    the kind of backup the execute run being previewed will add: a full one takes one place of
    the floor, a snapshot becomes the newest snapshot."""
    require_keep(keep)
    block: dict[str, Any] = {
        "keep": keep,
        "floor": keep,  # full bundles: raised below when the retention policy governs this place
        "policy": {"status": "none"},
        "mode": "execute" if execute else "dry-run",
        "examined": [],
        "kept": [],
        "pruned" if execute else "would_prune": [],
        "skipped": [],
        "error": None,
    }
    if not execute:
        block["expects_new_backup"] = expect_new is not None
        block["expects_full_backup"] = expect_new == "full"
    try:
        with ExitStack() as stack:
            if execute:
                from .storage_retention import pass_lock

                try:
                    stack.enter_context(pass_lock(state_dir))
                except BlockingIOError:
                    block["error"] = "another retention or backup pass is running; nothing pruned"
                    return block
            root = Path(backup_dir).resolve(strict=True)
            try:
                policy = _governing_policy(root, state_dir, block)
            except Exception as error:  # noqa: BLE001 - what it protects is unknown
                block["policy"] = {"status": "invalid"}
                block["error"] = (
                    "the storage retention policy could not be read "
                    f"({backups._why(error)}); nothing pruned"
                )
                return block
            stack.enter_context(verification_pass())
            _retain(root, block, execute, own_backup, expect_new, policy)
    except Exception as error:  # noqa: BLE001 - the deploy already succeeded: report, never raise
        block["error"] = f"backup retention stopped: {backups._why(error)}"
    return block


def _governing_policy(root: Path, state_dir: Path, block: dict[str, Any]) -> RetentionPolicy | None:
    """The storage retention policy when ``root`` is its ``backup_root`` (it then raises the
    floor), else ``None``. Raises when the policy file cannot be read."""
    from .storage_retention import load_policy

    policy = load_policy(state_dir)
    if policy is None:
        return None
    if policy.backup_root is None or Path(policy.backup_root).resolve() != root:
        block["policy"] = {"status": "other_directory"}
        return None
    block["policy"] = {
        "status": "applies",
        "backup_keep_last": policy.backup_keep_last,
        "backup_min_restorable": policy.backup_min_restorable,
    }
    block["floor"] = max(block["keep"], policy.backup_keep_last or 0, policy.backup_min_restorable)
    return policy


def _policy_holds(
    root: Path,
    policy: RetentionPolicy,
    candidates: list[Candidate],
    now: datetime,
    expect_new: str | None,
) -> set[str]:
    """The names of the verified ``candidates`` the policy does not let go (module docstring)."""
    from .storage_retention import timer_min_current

    changes: dict[str, Any] = {"disk_free_min_bytes": None}  # no pressure deletions here
    if expect_new and policy.backup_keep_last:
        # The upcoming backup will be the newest one the policy counts.
        changes["backup_keep_last"] = policy.backup_keep_last - 1
    planned, _ = backups.plan_backups(
        root,
        policy.model_copy(update=changes),
        now=now,
        free_bytes=0,
        min_current_main=max(timer_min_current(policy) - (expect_new == "full"), 1),
    )
    listed = {c.path for c in planned}
    selected: set[str] = set()  # stays empty while the policy does not prune on its own
    if prune_enabled(policy):
        selected = {c.path for c in planned if c.decision == "delete"}
    reasoned = {
        c.path
        for c in planned
        if c.decision == "keep" and c.reasons and c.reasons != ["unverified"]
    }
    return {
        c.path
        for c in candidates
        if c.path in reasoned
        or c.path not in listed
        or backups._older_full(root, c)
        or (c.path.startswith(AUTO_PREFIX) and c.path not in selected)
    }


def _retain(
    root: Path,
    block: dict[str, Any],
    execute: bool,
    own_backup: str | None,
    expect_new: str | None,
    policy: RetentionPolicy | None,
) -> None:
    now = datetime.now(UTC)
    full, snapshots, bad = _examine(root, block)
    new_full = expect_new == "full"
    # The deploy's own backup first, whatever its stamp says; then the newest, until the floor
    # is filled with different backups (a copy adds nothing).
    full.sort(key=lambda c: c.path != own_backup)
    floor: list[Candidate] = []
    older: list[Candidate] = []
    for candidate in full:
        filled = backups.distinct_backups(floor) + new_full >= block["floor"]
        (older if filled else floor).append(candidate)
    enough = backups.distinct_backups(floor) + new_full >= MIN_KEEP_AUTO_BACKUPS

    newest = None if expect_new == "snapshot" or not snapshots else snapshots[0].path
    points = [c for c in snapshots if c.path in (own_backup, newest)]
    spare = [c for c in snapshots if c not in points]
    kept = [*floor, *points]
    block["kept"] += [{"name": c.path, "verified": True} for c in _newest_first(kept, own_backup)]

    held: dict[str, str] = {}
    if not enough:
        why = f"fewer than {MIN_KEEP_AUTO_BACKUPS} verified full backups would remain"
        held = {c.path: why for c in spare}
    if policy is not None:
        beyond = [*older, *spare]
        by_policy = _policy_holds(root, policy, beyond, now, expect_new) if beyond else set()
        block["policy"]["held"] = [c.path for c in beyond if c.path in by_policy]
        held |= dict.fromkeys(by_policy, "the storage retention policy keeps it")
    rest = _newest_first([*older, *spare], own_backup)
    for candidate in rest:
        if candidate.path in held:
            block["kept"].append(
                {"name": candidate.path, "verified": True, "reason": held[candidate.path]}
            )
    rest = [c for c in rest if c.path not in held]

    doomed: list[Candidate] = []
    for name, reason in bad:
        why = None
        if name == own_backup:
            why = "the backup of this deploy"
        elif policy is not None:
            why = "left to the storage retention policy"  # it quarantines, which can be undone
            block["policy"]["held"].append(name)
        elif not enough:
            why = f"fewer than {MIN_KEEP_AUTO_BACKUPS} verified full backups would remain"
        else:
            found, _ = backups.plan_unrestorable(root, [{"path": name}], now=now)
            doomed += found
            if not found:
                why = "not definitely corrupt, or changed within the last day"
        if why is not None:
            block["kept"].append(
                {"name": name, "verified": False, "reason": f"{reason}; kept: {why}"}
            )
    doomed += reversed(rest)  # oldest first
    if not execute:
        block["would_prune"] = [_row(c, c.size_bytes) for c in doomed]
        return

    for candidate in doomed:
        # Raises, which stops the pruning, when the floor no longer holds; before a snapshot
        # goes, the one kept as the rollback point must still be good too.
        for keeper in kept if candidate in spare else floor:
            backups.verify_candidate(root, keeper, rollback=True)
        try:
            block["pruned"].append(_remove(root, candidate, now))
        except (OSError, ValueError, backups.BackupRetentionError) as error:
            reason = f"not pruned: {backups._why(error)}"
            block["skipped"].append({"name": candidate.path, "reason": reason})
            block["error"] = "one or more backups could not be pruned (see skipped)"


def _newest_first(candidates: list[Candidate], own_backup: str | None) -> list[Candidate]:
    """By creation time, with the deploy's own backup before all others."""
    ordered = sorted(candidates, key=lambda c: backups._parse_time(c.created_at), reverse=True)
    return sorted(ordered, key=lambda c: c.path != own_backup)


def _examine(
    root: Path, block: dict[str, Any]
) -> tuple[list[Candidate], list[Candidate], list[tuple[str, str]]]:
    """The verified full bundles and the verified pre-migration snapshots, each newest first,
    and the backups that fail with the reason."""
    stamped: list[tuple[str, str]] = []
    names = sorted(os.listdir(root))
    for name in names:
        match = _AUTOMATIC.fullmatch(name)
        if match is None:
            base = name.removesuffix(backups.COMPANION_SUFFIX)
            if base != name and base in names and _AUTOMATIC.fullmatch(base):
                continue  # config copies: they go or stay with their backup
            reason = (
                "backup of an extra state directory"
                if _EXTRA.fullmatch(name)
                else "not an automatic backup name"
            )
        else:
            reason = _not_a_backup(root / name)
        if reason is None:
            stamped.append((match.group(1), name))
        else:
            block["skipped"].append({"name": name, "reason": reason})

    full: list[Candidate] = []
    snapshots: list[Candidate] = []
    bad: list[tuple[str, str]] = []
    for _stamp, name in sorted(stamped, reverse=True):
        block["examined"].append(name)
        try:
            manifest = backups._manifest(root / name)
            candidate = Candidate(
                kind="backup",
                ref=manifest["backup_id"],
                path=name,
                size_bytes=_size(root, name),
                sha256=manifest["sha256"],
                created_at=manifest["created_at"],
                decision="keep",
            )
            backups.verify_candidate(root, candidate, rollback=True)
        except (OSError, ValueError, backups.BackupRetentionError) as error:
            bad.append((name, f"unverified: {backups._why(error)}"))
        else:
            snapshot = manifest.get("format") == "pre_migration_snapshot"
            (snapshots if snapshot else full).append(candidate)
    return _newest_first(full, None), _newest_first(snapshots, None), bad


def _not_a_backup(directory: Path) -> str | None:
    """Why an automatic name is not a backup this pass may judge, else ``None``."""
    mode = directory.lstat().st_mode
    if stat.S_ISLNK(mode):
        return "symlink"
    if not stat.S_ISDIR(mode):
        return "not a directory"
    if deleting_marker(directory) is not None:
        return "a removal that did not finish; the storage retention pass completes it"
    if any(
        os.path.lexists(directory / name)
        for name in (backups.MANIFEST_NAME, backups.SNAPSHOT_MANIFEST_NAME)
    ):
        return None
    if os.path.lexists(directory / backups.CHECKPOINT_MANIFEST_NAME):
        return "checkpoint: a record, not a restorable copy"
    return "no manifest: incomplete or not a backup"


def _size(root: Path, name: str) -> int:
    companion = backups._companion(root, name)
    copies = 0 if companion is None else backups._tree_bytes(companion)
    return backups._tree_bytes(root / name) + copies


def _row(candidate: Candidate, size: int) -> dict[str, Any]:
    verified = candidate.kind != backups.UNRESTORABLE_KIND
    return {"name": candidate.path, "bytes": size, "verified": verified}


def _remove(root: Path, candidate: Candidate, now: datetime) -> dict[str, Any]:
    """Remove one backup and its config copies. The called deletions refuse a backup that is not
    a plain direct child of ``root`` or not the one examined, and follow no symlink."""
    name = candidate.path
    if candidate.kind != backups.UNRESTORABLE_KIND:
        removed = backups.delete_backup(root, candidate, rollback=True)
        copies = removed.get("companion")
    else:
        removed, copies = backups.delete_unrestorable(root, candidate, now=now), None
        companion = backups._companion(root, name)
        if companion is not None:
            size = backups._tree_bytes(companion)
            try:
                shutil.rmtree(companion)
                copies = "removed"
                removed["size_bytes"] += size
            except OSError as error:
                copies = f"not removed: {backups._why(error)}"
    if copies is None and os.path.lexists(root / (name + backups.COMPANION_SUFFIX)):
        copies = "left: not only config copies"
    row = _row(candidate, removed["size_bytes"])
    return row if copies is None else {**row, "config_copies": copies}


__all__ = ["apply_retention", "require_keep"]
