"""Storage retention policy: plan (dry run), apply, receipts and a control-plane timer.

Nothing here decides what is safe to delete: the backup and artifact modules do, and they
keep everything referenced by a live campaign, lineage or an unreleased hold. This module
only runs them, lists the result first, applies only a plan whose digest the caller saw,
and writes every action to a private receipt (size and digest of each thing removed).
With no policy file, or no knob set, nothing is ever selected.

Two explicit options narrow or extend a manual run, and both change the plan digest, so an
apply must be given the same options as the plan it was listed from:

* ``backups_only`` plans backups alone and never walks artifacts, large artifacts or test
  scratch;
* ``remove_unrestorable`` also lists, for deletion, control database backups that restore
  definitely rejects. The run is refused unless at least two restorable control database
  backups remain, and right before the first such removal two kept ones are re-hashed. Neither
  the timer nor the HTTP routes ever pass it. It also lists, first, directories that never
  became a backup (``storage_retention_abandoned``); a plan that deletes only those needs no
  restorable backup to remain.

A run that is not ``backups_only`` also garbage-collects the data root's cut segments
(``segment_gc``). It has no knob: a dry run lists what no snapshot or cut names, an apply deletes
what is unreferenced *then*. The receipt's ``segment_gc`` section reports it; the plan and its
digest do not cover it.
"""

from __future__ import annotations

import fcntl
import functools
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .sqlite_diagnostics import loop_error_label
from .storage_retention_models import (
    OPTIONAL_DIGEST_KEYS,
    POLICY_FILE,
    Candidate,
    Plan,
    RetentionPolicy,
    disk_pressure_enabled,
    prune_enabled,
    receipt_dir,
    scheduled_enabled,
)

log = logging.getLogger(__name__)


VERIFY_SUFFIX = ".verify.json"  # sweep receipts are findable without reading every receipt
VERIFY_KEEP = 14
# One writing pass at a time per state directory: a scheduled backup pass, a timer apply and a
# manual or agent apply all take it, so no apply deletes against a plan another pass made stale.
PASS_LOCK = ".scheduled-pass.lock"
# A cut stores its segments before its manifest: a younger segment is never collected.
SEGMENT_GRACE_SECONDS = 3600


class RetentionError(ValueError):
    """The policy or a requested apply is not acceptable; nothing was deleted."""


def _now() -> datetime:
    return datetime.now(UTC)


@contextmanager
def pass_lock(state_dir: Path) -> Iterator[None]:
    """Hold the non-blocking retention pass lock; raises ``BlockingIOError`` when it is held."""
    directory = receipt_dir(state_dir)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(
        directory / PASS_LOCK, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600
    )
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(descriptor)  # closing releases the lock


def load_policy(state_dir: Path) -> RetentionPolicy | None:
    """The operator's policy file, or ``None`` when there is none (then nothing is selected)."""
    path = state_dir / POLICY_FILE
    try:
        raw = path.read_text()
    except FileNotFoundError:
        return None
    try:
        return RetentionPolicy.model_validate_json(raw)
    except ValidationError as error:
        raise RetentionError(
            f"{POLICY_FILE} is invalid: {error.error_count()} problem(s)"
        ) from None


def policy_digest(policy: RetentionPolicy) -> str:
    # Keys added later count only once an operator sets them, so an existing file's digest
    # (and every plan digest listed from it) is unchanged by an upgrade.
    values = {
        key: value
        for key, value in policy.model_dump(mode="json").items()
        if not (key in OPTIONAL_DIGEST_KEYS and value is None)
    }
    body = json.dumps(values, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()


def _artifact_backend(state_dir: Path) -> Any:
    from .project_artifacts import FilesystemProjectArtifactBackend
    from .store import _database_path

    return FilesystemProjectArtifactBackend(_database_path(state_dir).parent / "project-artifacts")


def verify_cache(state_dir: Path, policy: RetentionPolicy, now: datetime | None = None) -> Any:
    """The remembered verifications; an entry is trusted for the policy's verify interval."""
    from .storage_retention_verify_cache import VerifyCache

    return VerifyCache.for_state(
        receipt_dir(state_dir),
        max_age_seconds=policy.backup_verify_interval_hours * 3600,
        now=now or _now(),
    )


def timer_min_current(policy: RetentionPolicy | None) -> int:
    """How many restorable current-schema backups a timer-triggered deletion must leave:
    the policy's ``backup_min_restorable`` when it has a ``backup_root``, else 0."""
    if policy is None or policy.backup_root is None:
        return 0
    return policy.backup_min_restorable


def build_plan(
    state_dir: Path,
    policy: RetentionPolicy | None,
    *,
    now: datetime | None = None,
    backups_only: bool = False,
    remove_unrestorable: bool = False,
    min_current_main: int = 0,
    disk_pressure: bool = False,
    free_bytes: Callable[[], int] | None = None,
    transition_free_bytes: Callable[[], int] | None = None,
    release_room_pin: bool = False,
    pressure_snapshot_release: bool = False,
):
    """Dry-run listing of everything the policy would delete or keep, with reasons.
    ``disk_pressure`` marks a disk-pressure prune's plan, which may also take older-schema full
    bundles beyond the rollback points.

    ``free_bytes`` reads free space on the backup filesystem (default: ``shutil.disk_usage``);
    ``transition_free_bytes`` replaces it only in a migration transition plan (the scheduled
    pass's room prune). ``release_room_pin`` is for that room prune only, and
    ``pressure_snapshot_release`` for the disk-pressure pass only
    (``storage_retention_backups.plan_backups``)."""
    now = now or _now()
    policy = policy or RetentionPolicy()
    candidates: list[Candidate] = []
    skipped: list[dict[str, Any]] = []
    if policy.backup_root is not None:
        from .storage_retention_backups import (
            MIN_RESTORABLE_FOR_REMOVAL,
            plan_backups,
            plan_unrestorable,
        )

        root = Path(policy.backup_root)
        cache = verify_cache(state_dir, policy, now)
        found, bad = plan_backups(
            root,
            policy,
            now=now,
            free_bytes=free_bytes or (lambda: shutil.disk_usage(root).free),
            cache=cache,
            verify_all_bundles=remove_unrestorable,
            min_restorable_main=MIN_RESTORABLE_FOR_REMOVAL if remove_unrestorable else 0,
            min_current_main=min_current_main,
            disk_pressure=disk_pressure,
            transition_free_bytes=transition_free_bytes,
            release_room_pin=release_room_pin,
            pressure_snapshot_release=pressure_snapshot_release,
        )
        cache.save()
        if remove_unrestorable:
            from .storage_retention_abandoned import plan_abandoned

            removable, bad = plan_unrestorable(root, bad, now=now)
            abandoned = plan_abandoned(root, now=now)  # never a backup: listed and removed first
            names = {c.path for c in abandoned}
            bad = [s for s in bad if s.get("path") not in names]
            found = [*abandoned, *found, *removable]
        skipped += bad
        candidates += found
    options = {"backups_only": backups_only, "remove_unrestorable": remove_unrestorable}
    if backups_only:
        return Plan(now.isoformat(), policy_digest(policy), candidates, skipped, **options)
    if policy.artifact_max_age_days is not None:
        from .storage_retention_artifacts import list_artifact_candidates

        found, bad = list_artifact_candidates(state_dir, policy, now=now)
        candidates += found
        skipped += bad
    if policy.reclaim_orphaned_large_artifacts:
        from .storage_retention_large import list_large_candidates

        found, bad = list_large_candidates(state_dir, policy, now=now)
        candidates += found
        skipped += bad
    if policy.reclaim_test_scratch:
        from .storage_retention_test_scratch import plan_test_scratch

        found, bad = plan_test_scratch(policy, now=now)
        candidates += found
        skipped += bad
    return Plan(now.isoformat(), policy_digest(policy), candidates, skipped, **options)


def _reason(error: Exception) -> str:
    """Why a step failed: our own and the store's refusals are fixed text; anything else
    (an OS error can carry a path) is named by type only."""
    from .store import Conflict, NotFound, StoreError

    if isinstance(error, RetentionError | Conflict | NotFound | StoreError):
        return str(error)[:300]
    if type(error).__name__ in {
        "BackupRetentionError",
        "RetentionDeleteError",
        "LargeReclaimError",
        "ScratchError",
    }:
        return str(error)[:300]
    return type(error).__name__


def free_space_reader(policy: RetentionPolicy) -> Callable[[], int]:
    """Free bytes on the backup filesystem (its nearest existing ancestor); raises if unread."""
    from .disk_guard import _measure

    assert policy.backup_root is not None
    root = Path(policy.backup_root)
    return lambda: _measure(root, None)[1]


def _pressure_refusal(policy: RetentionPolicy, free_bytes: Callable[[], int] | None) -> str | None:
    """Why a disk-pressure timer apply may not run now, or ``None`` (fail closed)."""
    if not disk_pressure_enabled(policy):
        return "disk-pressure pruning is not enabled by this policy"
    threshold = policy.disk_free_min_bytes
    assert threshold is not None
    try:
        free = int((free_bytes or free_space_reader(policy))())
    except Exception:  # noqa: BLE001 - unreadable free space never authorizes a deletion
        return "free disk space could not be read"
    if free >= threshold:
        return "free disk space is no longer below disk_free_min_bytes"
    return None


def _write_receipt(directory: Path, name: str, receipt: dict[str, Any]) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    temporary = directory / f".{name}.tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        json.dump(receipt, handle, sort_keys=True, indent=1)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, directory / name)


def run(
    state_dir: Path,
    *,
    mode: str,
    trigger: str,
    expect_plan_digest: str | None = None,
    now: datetime | None = None,
    delete_backup: Callable[..., dict] | None = None,
    delete_artifact: Callable[..., dict] | None = None,
    delete_large: Callable[..., dict] | None = None,
    delete_scratch: Callable[..., dict] | None = None,
    backups_only: bool = False,
    remove_unrestorable: bool = False,
    min_current_main: int | None = None,
    holding_pass_lock: bool = False,
    disk_pressure: bool = False,
    free_bytes: Callable[[], int] | None = None,
    transition_free_bytes: Callable[[], int] | None = None,
    release_room_pin: bool = False,
    pressure_snapshot_release: bool = False,
    live: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Plan, and in ``apply`` mode delete; every run leaves a receipt, rewritten per deletion.

    ``apply`` requires the digest of a plan the caller has seen (``expect_plan_digest``);
    if the fresh plan no longer matches, nothing is deleted. The timer passes the digest of
    its own fresh plan, which is allowed only when the policy sets ``auto_apply``.
    ``backups_only`` and ``remove_unrestorable`` are described in the module docstring; the
    latter is accepted only from a manual run.

    ``min_current_main`` is the number of restorable current-schema control database backups a
    deletion must leave: ``None`` means the policy's floor for a timer run and 0 (today's keep
    floor) for a manual or agent run. A timer apply is allowed with ``auto_apply``, or when it
    is ``backups_only`` and the policy's scheduled pruning is on.

    An ``apply`` holds the retention pass lock from planning to the last deletion and is refused
    (with a receipt) while another pass holds it. ``holding_pass_lock`` is for the scheduled
    backup pass, which already holds it.

    ``disk_pressure`` marks the timer's disk-pressure prune (ADR 0289): a ``backups_only`` timer
    apply allowed by ``disk_pressure_auto_apply`` while free space on the backup filesystem,
    read again here through ``free_bytes``, is below ``disk_free_min_bytes``. If free space
    cannot be read, or is no longer below the threshold, the apply is refused.

    ``release_room_pin`` is the scheduled backup pass's room prune only (a ``timer``,
    ``backups_only`` run; refused with ``disk_pressure``, ``remove_unrestorable`` or any other
    trigger): in a migration transition plan it may release the pin of an older full bundle
    older than the floor, and as a last resort for room the newest pre-migration snapshot;
    after the transition the older-schema full bundles kept as rollback points (ADR 0311
    amendment; two verified full bundles always stay). A snapshot is released only once the
    floor holds a verified current-schema full bundle (re-checked at apply) and only while
    ``live`` (default: ``storage_retention_pacing.live_work``; an error counts as live) reads
    nothing live, checked before the first deletion and again right before the snapshot's.

    ``pressure_snapshot_release`` (refused without ``disk_pressure``, so never together with
    ``release_room_pin``) lets the disk-pressure prune release that same snapshot, and nothing
    else, under the same conditions and checks; it may give only partial relief.
    """
    from .storage_retention_pacing import pacer_for, pacing, verification_pass

    with ExitStack() as stack:
        busy = False
        if mode == "apply" and not holding_pass_lock:
            try:
                stack.enter_context(pass_lock(state_dir))
            except BlockingIOError:
                busy = True
        # One pass: each bundle is fully verified at most once, and reads are paced while
        # work is live (storage_retention_pacing).
        stack.enter_context(verification_pass())
        try:
            paced_policy = load_policy(state_dir)
        except RetentionError:
            paced_policy = None  # _run refuses it with its own receipt
        if paced_policy is not None:
            stack.enter_context(pacing(pacer_for(state_dir, paced_policy)))
        return _run(
            state_dir,
            mode=mode,
            trigger=trigger,
            expect_plan_digest=expect_plan_digest,
            now=now,
            delete_backup=delete_backup,
            delete_artifact=delete_artifact,
            delete_large=delete_large,
            delete_scratch=delete_scratch,
            backups_only=backups_only,
            remove_unrestorable=remove_unrestorable,
            min_current_main=min_current_main,
            busy=busy,
            disk_pressure=disk_pressure,
            free_bytes=free_bytes,
            transition_free_bytes=transition_free_bytes,
            release_room_pin=release_room_pin,
            pressure_snapshot_release=pressure_snapshot_release,
            live=live,
        )


def _run(
    state_dir: Path,
    *,
    mode: str,
    trigger: str,
    expect_plan_digest: str | None,
    now: datetime | None,
    delete_backup: Callable[..., dict] | None,
    delete_artifact: Callable[..., dict] | None,
    delete_large: Callable[..., dict] | None,
    delete_scratch: Callable[..., dict] | None,
    backups_only: bool,
    remove_unrestorable: bool,
    min_current_main: int | None,
    busy: bool,
    disk_pressure: bool = False,
    free_bytes: Callable[[], int] | None = None,
    transition_free_bytes: Callable[[], int] | None = None,
    release_room_pin: bool = False,
    pressure_snapshot_release: bool = False,
    live: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    if mode not in {"dry_run", "apply"} or trigger not in {"timer", "manual", "agent"}:
        raise RetentionError("mode is dry_run or apply; trigger is timer, manual or agent")
    if remove_unrestorable and trigger != "manual":
        raise RetentionError("removing unrestorable backups is a manual run only")
    if disk_pressure and (trigger != "timer" or not backups_only or mode != "apply"):
        raise RetentionError("a disk-pressure prune is a backups-only timer apply")
    if release_room_pin and (
        disk_pressure or remove_unrestorable or not backups_only or trigger != "timer"
    ):
        raise RetentionError("only the scheduled backup's room prune may release a rollback pin")
    if pressure_snapshot_release and not disk_pressure:
        raise RetentionError("only a disk-pressure prune may release the snapshot under pressure")
    policy = load_policy(state_dir)
    if min_current_main is None:
        min_current_main = timer_min_current(policy) if trigger == "timer" else 0
    started = (now or _now()).isoformat()
    run_id = uuid.uuid4().hex
    plan = build_plan(
        state_dir,
        policy,
        now=now,
        backups_only=backups_only,
        remove_unrestorable=remove_unrestorable,
        min_current_main=min_current_main,
        disk_pressure=disk_pressure,
        free_bytes=free_bytes,
        transition_free_bytes=transition_free_bytes,
        release_room_pin=release_room_pin,
        pressure_snapshot_release=pressure_snapshot_release,
    )
    receipt: dict[str, Any] = {
        "run_id": run_id,
        "started_at": started,
        "finished_at": None,
        "mode": mode,
        "trigger": trigger,
        "policy_digest": plan.policy_digest,
        "plan_digest": plan.digest(),
        "plan": plan.as_dict(),
        "deleted": [],
        "failed": [],
        "bytes_freed": 0,
        "status": "started",
        "scope": "backups" if backups_only else "all",
        "remove_unrestorable": remove_unrestorable,
        "min_current_main": min_current_main,
    }
    if disk_pressure:
        receipt["disk_pressure"] = True
    transition = False
    if policy is not None and policy.backup_root is not None:
        from .storage_retention_backups import (
            CURRENT_RELEASED,
            CURRENT_RELEASED_REASON,
            PIN_RELEASED_REASON,
            PIN_RELEASED_STRICT_REASON,
            SUPERSEDED_RELEASED,
            SUPERSEDED_RELEASED_REASON,
            is_transition_plan,
            pin_released,
            snapshot_kept,
            transition_blocked,
            transition_floor,
            transition_unchecked,
        )

        transition = is_transition_plan(plan.candidates)
        blocked = transition_blocked(plan.skipped)
        if blocked:
            # A current-schema backup fails verification: the strict floor stays (ADR 0311).
            receipt["transition_blocked"] = blocked
        if transition:
            # The migration transition floor (ADR 0311 amendment): no current-schema backup
            # yet, so the newest verified older-schema bundles stand in for it.
            receipt["floor_mode"] = "transition"
            receipt["transition_floor"] = transition_floor(
                Path(policy.backup_root), plan.candidates
            )
            unchecked = transition_unchecked(plan.skipped)
            if unchecked:
                receipt["transition_unchecked"] = unchecked
        released = pin_released(plan.candidates)
        if released:
            # The scheduled room prune deletes an older full bundle older than the floor (a
            # current-schema backup and another full bundle remain), or after the transition
            # an older-schema rollback point and, oldest first, current-schema backups older
            # than the strict floor (two verified current-schema backups remain; ADR 0311
            # amendment). What was really removed is recorded per deletion below.
            receipt["pin_released"] = released
            receipt["pin_released_reason"] = (
                CURRENT_RELEASED_REASON
                if released == CURRENT_RELEASED
                else SUPERSEDED_RELEASED_REASON
                if released == SUPERSEDED_RELEASED
                else PIN_RELEASED_REASON
                if transition
                else PIN_RELEASED_STRICT_REASON
            )
        kept_note = snapshot_kept(plan.skipped)
        if kept_note:
            receipt["snapshot_release_refused"] = kept_note
    moment = (now or _now()).astimezone(UTC)
    name = f"{moment.strftime('%Y%m%dT%H%M%S%f')}Z-{run_id}.json"
    directory = receipt_dir(state_dir)
    if remove_unrestorable:
        from .storage_retention_backups import (
            MIN_RESTORABLE_FOR_REMOVAL,
            distinct_backups,
            restorable_main_kept,
        )

        refusal = None
        if policy is None or policy.backup_root is None:
            refusal = "removing unrestorable backups needs a backup_root"
        elif {c.kind for c in plan.deletions()} == {"abandoned_incomplete"}:
            pass  # they never were backups: no restorable floor applies
        elif distinct_backups(restorable_main_kept(plan.candidates)) < MIN_RESTORABLE_FOR_REMOVAL:
            refusal = (
                f"removing unrestorable backups needs at least {MIN_RESTORABLE_FOR_REMOVAL} "
                "restorable control database backups to remain"
            )
        if refusal is not None:
            receipt.update(status="refused", reason=refusal, finished_at=_now().isoformat())
            _write_receipt(directory, name, receipt)
            raise RetentionError(refusal)
    if mode == "apply":
        refusal = None
        if policy is None:
            refusal = "no retention policy is configured"
        elif busy:
            refusal = "another retention pass is running; list the plan again when it ends"
        elif disk_pressure and min_current_main < max(policy.backup_min_restorable, 2):
            refusal = "a disk-pressure prune needs the restorable-backup floor"
        elif disk_pressure:
            refusal = _pressure_refusal(policy, free_bytes)
        elif trigger == "timer" and not (
            policy.auto_apply or (backups_only and prune_enabled(policy))
        ):
            refusal = "auto_apply is not enabled"
        if refusal is None and expect_plan_digest != plan.digest():
            refusal = "the plan changed since it was listed; list it again"
        if refusal is not None:
            # A refused apply is an action too: nothing was deleted, and the receipt says why.
            receipt.update(status="refused", reason=refusal, finished_at=_now().isoformat())
            _write_receipt(directory, name, receipt)
            raise RetentionError(refusal)
    _write_receipt(directory, name, receipt)
    if mode == "apply" and policy is not None and policy.backup_root is not None:
        from .storage_retention_backups import finish_deleting

        # A deletion a stopped pass left half done is finished first (never a listed backup).
        finish_deleting(Path(policy.backup_root))
    if mode == "apply":
        from .storage_retention_artifacts import delete_artifact as artifact_delete
        from .storage_retention_backups import OLDER_BEYOND_PINS, PIN_RELEASED, snapshot_released
        from .storage_retention_backups import delete_backup as backup_delete

        def checked_delete(root: Path, candidate: Candidate) -> dict[str, Any]:
            # Only a migration transition plan, or an older-schema rollback point the room
            # prune released or disk pressure took beyond the pins, lets an older-schema bundle
            # pass its delete check.
            rollback = transition or not {PIN_RELEASED, OLDER_BEYOND_PINS}.isdisjoint(
                candidate.reasons
            )
            return backup_delete(root, candidate, rollback=rollback)

        remove_backup = delete_backup or checked_delete
        snapshot = snapshot_released(plan.candidates)

        def is_live() -> bool:
            from .storage_retention_pacing import live_work

            try:
                return bool((live or functools.partial(live_work, state_dir))())
            except Exception:  # noqa: BLE001 - unreadable counts as live
                return True

        if snapshot is not None and is_live():
            # The deploy's snapshot is never released while work is live (ADR 0311 amendment).
            from .storage_retention_backups import SNAPSHOT_DEFERRED_LIVE

            reason = SNAPSHOT_DEFERRED_LIVE
            receipt.update(status="refused", reason=reason, finished_at=_now().isoformat())
            _write_receipt(directory, name, receipt)
            raise RetentionError(reason)
        remove_artifact = delete_artifact or artifact_delete
        remove_large = delete_large
        backend = None
        if delete_backup is None and any(c.kind == "backup" for c in plan.deletions()):
            # Plan to delete gap: the bundles that must survive are re-hashed once more, right
            # before the first deletion; if any no longer restores, nothing is deleted.
            from .storage_retention_backups import reverify_kept

            try:
                assert policy is not None and policy.backup_root is not None
                reverify_kept(
                    Path(policy.backup_root),
                    [c for c in plan.candidates if c.kind == "backup"],
                    transition=transition,
                    older_ok=disk_pressure,
                )
            except Exception as error:  # noqa: BLE001 - any failure refuses the whole apply
                reason = f"a kept bundle no longer verifies: {_reason(error)}"
                receipt.update(status="refused", reason=reason, finished_at=_now().isoformat())
                _write_receipt(directory, name, receipt)
                raise RetentionError(reason) from None
        if transition and any(c.kind == "backup" for c in plan.deletions()):
            # The transition floor, re-hashed (never from the cache) right before deletion.
            from .storage_retention_backups import require_transition_floor

            try:
                assert policy is not None and policy.backup_root is not None
                require_transition_floor(
                    Path(policy.backup_root), plan.candidates, min_current_main
                )
            except Exception as error:  # noqa: BLE001 - any failure refuses the whole apply
                reason = f"backups not removed: {_reason(error)}"
                receipt.update(status="refused", reason=reason, finished_at=_now().isoformat())
                _write_receipt(directory, name, receipt)
                raise RetentionError(reason) from None
        if (
            min_current_main > 0
            and not transition
            and any(c.kind in {"backup", "unrestorable_backup"} for c in plan.deletions())
        ):
            # The platform's own floor, re-hashed (never from the cache) right before deletion.
            from .storage_retention_backups import current_floor, floor_full

            try:
                assert policy is not None and policy.backup_root is not None
                confirmed = current_floor(
                    Path(policy.backup_root), plan.candidates, min_current_main
                )
                if "pin_released" in receipt:
                    # The strict floor a room release leaves, as just re-hashed (n9).
                    receipt["kept_full"] = floor_full(Path(policy.backup_root), confirmed)
            except Exception as error:  # noqa: BLE001 - any failure refuses the whole apply
                reason = f"backups not removed: {_reason(error)}"
                receipt.update(status="refused", reason=reason, finished_at=_now().isoformat())
                _write_receipt(directory, name, receipt)
                raise RetentionError(reason) from None
        if any(c.kind == "unrestorable_backup" for c in plan.deletions()):
            # The standing rule, checked again with full hashes right before removal.
            from .storage_retention_backups import (
                MIN_RESTORABLE_FOR_REMOVAL,
                require_restorable_main,
            )

            try:
                assert policy is not None and policy.backup_root is not None
                require_restorable_main(
                    Path(policy.backup_root), plan.candidates, MIN_RESTORABLE_FOR_REMOVAL
                )
            except Exception as error:  # noqa: BLE001 - any failure refuses the whole apply
                reason = f"unrestorable backups not removed: {_reason(error)}"
                receipt.update(status="refused", reason=reason, finished_at=_now().isoformat())
                _write_receipt(directory, name, receipt)
                raise RetentionError(reason) from None
        deletions = plan.deletions()
        if snapshot is not None:
            # The snapshot goes last, and only when every other deletion succeeded: a failed
            # co-deletion must not leave the current rollback point gone with no room made
            # (GB-74 review S1). The plan never pairs it with another deletion (S2); this keeps
            # the order safe should one appear.
            deletions = [*(c for c in deletions if c is not snapshot), snapshot]
        for candidate in deletions:
            if candidate is snapshot and receipt["failed"]:
                receipt.setdefault("kept_snapshot_after_failure", candidate.path)
                _write_receipt(directory, name, receipt)
                continue
            try:
                if candidate is snapshot and is_live():
                    # Checked again right before the snapshot goes: kept while anything is live.
                    from .storage_retention_backups import SNAPSHOT_DEFERRED_LIVE

                    raise RetentionError(SNAPSHOT_DEFERRED_LIVE)
                if candidate is snapshot and len(deletions) > 1 and delete_backup is None:
                    # Other deletions went first: the floor (with its verified current-schema
                    # full bundle, GB-74 round 3) is re-hashed again right before the snapshot.
                    from .storage_retention_backups import require_transition_floor

                    assert policy is not None and policy.backup_root is not None
                    require_transition_floor(
                        Path(policy.backup_root), plan.candidates, min_current_main
                    )
                if candidate.kind == "backup":
                    assert policy is not None and policy.backup_root is not None
                    removed = remove_backup(Path(policy.backup_root), candidate)
                elif candidate.kind == "unrestorable_backup":
                    from .storage_retention_backups import delete_unrestorable

                    if not remove_unrestorable:  # unreachable: only that plan lists them
                        raise RetentionError("unrestorable backups are removed only on request")
                    assert policy is not None and policy.backup_root is not None
                    removed = delete_unrestorable(
                        Path(policy.backup_root), candidate, now=now or _now()
                    )
                elif candidate.kind == "abandoned_incomplete":
                    from .storage_retention_abandoned import delete_abandoned

                    assert policy is not None and policy.backup_root is not None
                    removed = delete_abandoned(
                        Path(policy.backup_root), candidate, now=now or _now()
                    )
                elif candidate.kind == "test_scratch":
                    from .storage_retention_test_scratch import (
                        delete_test_scratch,
                        resolve_root,
                    )

                    assert policy is not None
                    remove_scratch = delete_scratch or delete_test_scratch
                    removed = remove_scratch(resolve_root(policy), candidate)
                elif candidate.kind == "large_artifact":
                    if remove_large is None:
                        from .storage_retention_large import delete_large as large_delete

                        remove_large = large_delete
                    removed = remove_large(state_dir, candidate, run_id=run_id)
                elif candidate.kind == "artifact":
                    backend = backend or _artifact_backend(state_dir)
                    removed = remove_artifact(state_dir, backend, candidate, run_id=run_id)
                else:
                    raise RetentionError("unknown candidate kind")
                receipt["deleted"].append(
                    {
                        "kind": candidate.kind,
                        "ref": candidate.ref,
                        "path": candidate.path,
                        "size_bytes": removed.get("size_bytes", candidate.size_bytes),
                        "sha256": removed.get("sha256", candidate.sha256),
                        "reasons": candidate.reasons,
                        "deleted_at": _now().isoformat(),
                        **({"companion": removed["companion"]} if "companion" in removed else {}),
                    }
                )
                receipt["bytes_freed"] += int(receipt["deleted"][-1]["size_bytes"])
                from .storage_retention_backups import CURRENT_RELEASED, SUPERSEDED_RELEASED

                if SUPERSEDED_RELEASED in candidate.reasons:
                    # Recorded only once each is really gone, with the floor that remains.
                    from .storage_retention_backups import kept_full as floor_kept

                    assert policy is not None and policy.backup_root is not None
                    receipt["kept_full"] = floor_kept(Path(policy.backup_root), plan.candidates)
                    receipt.setdefault("released_superseded", []).append(
                        {
                            "name": candidate.path,
                            "size_bytes": receipt["deleted"][-1]["size_bytes"],
                        }
                    )
                if CURRENT_RELEASED in candidate.reasons:
                    # Recorded only once each is really gone.
                    receipt.setdefault("released_current", []).append(
                        {
                            "name": candidate.path,
                            "size_bytes": receipt["deleted"][-1]["size_bytes"],
                        }
                    )
                if candidate is snapshot:
                    # Recorded only once the snapshot is really gone (ADR 0311 amendment).
                    from .storage_retention_backups import (
                        SNAPSHOT_RELEASED,
                        SNAPSHOT_RELEASED_PRESSURE_REASON,
                        SNAPSHOT_RELEASED_REASON,
                        kept_full,
                    )

                    assert policy is not None and policy.backup_root is not None
                    receipt["pin_released"] = SNAPSHOT_RELEASED
                    receipt["pin_released_reason"] = (
                        SNAPSHOT_RELEASED_PRESSURE_REASON
                        if disk_pressure
                        else SNAPSHOT_RELEASED_REASON
                    )
                    receipt["kept_full"] = kept_full(Path(policy.backup_root), plan.candidates)
                    receipt["released_snapshot"] = {
                        "name": candidate.path,
                        "size_bytes": receipt["deleted"][-1]["size_bytes"],
                    }
            except Exception as error:  # noqa: BLE001 - one refusal must not stop the rest
                failure = {
                    "kind": candidate.kind,
                    "ref": candidate.ref,
                    "error": type(error).__name__,
                    "reason": _reason(error),
                }
                if getattr(error, "tombstoned", False):
                    failure["state_after"] = "tombstoned"  # reserved, not deleted
                receipt["failed"].append(failure)
            _write_receipt(directory, name, receipt)  # durable after every deletion
    if policy is not None and not backups_only:

        def record(report: dict[str, Any]) -> None:
            receipt["segment_gc"] = report
            _write_receipt(directory, name, receipt)

        collected = segment_gc(state_dir, apply=mode == "apply", now=now, record=record)
        if collected is not None:
            receipt["segment_gc"] = collected
    receipt["finished_at"] = _now().isoformat()
    receipt["status"] = "failed" if receipt["failed"] else "complete"
    _write_receipt(directory, name, receipt)
    return receipt


class _SegmentGcRefused(Exception):  # noqa: N818 - names the outcome
    """What references the segments is not fully known, so none may be deleted (fixed text)."""


def _open_directory(name: str | Path, parent: int | None = None) -> int:
    """A directory's descriptor; a symlink in its place is an ``OSError``."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    return os.open(name, flags, dir_fd=parent)


def _database_segments(state_dir: Path) -> set[str]:
    """Every sha256 an external snapshot file names, whoever owns the row. Refuses while a cut
    runs: it may have reused an old segment that no manifest names yet."""
    from .store import _database_path

    uri = _database_path(state_dir).absolute().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
            running = connection.execute(
                "SELECT 1 FROM research_data_requests WHERE kind='cut' AND status='running' LIMIT 1"
            ).fetchone()
            rows = connection.execute("SELECT DISTINCT file_sha256 FROM snapshot_external_files")
            found = {row[0] for row in rows}
    except sqlite3.Error:
        raise _SegmentGcRefused("the control database cannot be read") from None
    if running is not None:
        raise _SegmentGcRefused("a data cut is running")
    return found


def _manifest_segments(cut: int) -> set[str]:
    """The segments named by the manifest in an open cut directory (none: not a finished cut)."""
    from .cut_manifest_reader import MAX_CUT_MANIFEST_BYTES
    from .dated_rows import CUT_MANIFEST, CUT_VERSION
    from .dated_rows_segments import _checked_manifest

    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        descriptor = os.open(CUT_MANIFEST, flags, dir_fd=cut)
    except FileNotFoundError:
        return set()
    with open(descriptor, "rb") as handle:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("not a regular file")
        content = handle.read(MAX_CUT_MANIFEST_BYTES + 1)
    if len(content) > MAX_CUT_MANIFEST_BYTES:
        raise ValueError("over the manifest limit")
    manifest = json.loads(content)
    if isinstance(manifest, dict) and manifest.get("version") == CUT_VERSION:
        return set()  # a v1 cut keeps its rows beside the manifest
    return {segment["sha256"] for segment in _checked_manifest(content)["segments"]}


def _cut_segments(root: int) -> set[str]:
    """Every sha256 a ``cuts/*/dated-rows.json`` lists. One that cannot be read refuses all."""
    found: set[str] = set()
    try:
        with ExitStack() as opened:
            cuts = _open_directory("cuts", root)
            opened.callback(os.close, cuts)
            for name in os.listdir(cuts):
                if stat.S_ISREG(os.stat(name, dir_fd=cuts, follow_symlinks=False).st_mode):
                    continue  # a stray file is no cut
                cut = _open_directory(name, cuts)
                try:
                    found |= _manifest_segments(cut)
                finally:
                    os.close(cut)
    except Exception:  # noqa: BLE001 - whatever is wrong, the references are not known
        raise _SegmentGcRefused("a cut manifest cannot be read") from None
    return found


def _collect_segments(
    state_dir: Path,
    root: int,
    segments: int,
    now: datetime,
    apply: bool,
    record: Callable[[dict[str, Any]], None],
) -> dict[str, Any]:
    # The database first: a cut that finishes in between is seen running here or by its manifest.
    kept = _database_segments(state_dir)
    kept |= _cut_segments(root)
    unreferenced: list[dict[str, Any]] = []
    deleted: list[str] = []
    report: dict[str, Any] = {
        "status": "started",
        "unreferenced": unreferenced,
        "deleted": deleted,
        "failed": [],
        "bytes_freed": 0,
    }
    with ExitStack() as opened:
        folders: dict[str, int] = {}
        for prefix in sorted(os.listdir(segments)):
            if not re.fullmatch(r"[0-9a-f]{2}", prefix):
                continue
            folder = folders[prefix] = _open_directory(prefix, segments)
            opened.callback(os.close, folder)
            for name in sorted(os.listdir(folder)):
                if not re.fullmatch(r"[0-9a-f]{64}", name) or name[:2] != prefix or name in kept:
                    continue
                info = os.stat(name, dir_fd=folder, follow_symlinks=False)
                age = now.timestamp() - info.st_mtime
                if stat.S_ISREG(info.st_mode) and age >= SEGMENT_GRACE_SECONDS:
                    unreferenced.append({"sha256": name, "size_bytes": info.st_size})
        if apply and unreferenced:
            record(report)  # what is about to go is durable before the first deletion
            for item in unreferenced:
                name = item["sha256"]
                try:
                    os.unlink(name, dir_fd=folders[name[:2]])
                except OSError as error:
                    report["failed"].append({"sha256": name, "error": type(error).__name__})
                else:
                    deleted.append(name)
                    report["bytes_freed"] += item["size_bytes"]
    report["status"] = "failed" if report["failed"] else "complete"
    return report


def segment_gc(
    state_dir: Path,
    *,
    apply: bool,
    now: datetime | None = None,
    record: Callable[[dict[str, Any]], None] = lambda report: None,
) -> dict[str, Any] | None:
    """List, and with ``apply`` delete, the segments that nothing references.

    A segment is kept while a ``snapshot_external_files`` row or a cut manifest names it, or
    while it is younger than ``SEGMENT_GRACE_SECONDS``. Nothing is deleted (status ``refused``)
    unless every reference could be read and no cut is running. An apply holds the segment
    store's lock throughout, so a cut that starts meanwhile stores its segments afterwards and
    never reuses one deleted here. No symlink below the data root is followed. ``None``: there
    is no data root or no segment store. Never raises."""
    from .research_data_config import load_data_config
    from .segment_store import SEGMENTS_DIRECTORY, SegmentStore

    try:
        config = load_data_config(state_dir)
        if config is None:
            return None
        data_root = Path(config.data_root)
        with ExitStack() as stack:
            try:
                # The root is the operator's own path and may be a link.
                root = os.open(data_root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
                stack.callback(os.close, root)
                segments = _open_directory(SEGMENTS_DIRECTORY, root)
            except FileNotFoundError:
                return None
            stack.callback(os.close, segments)
            if apply:
                stack.enter_context(SegmentStore(data_root)._locked())
            return _collect_segments(state_dir, root, segments, now or _now(), apply, record)
    except _SegmentGcRefused as error:
        reason = str(error)
    except Exception as error:  # noqa: BLE001 - never stops the pass; an OS error carries a path
        reason = type(error).__name__
    log.warning("segment garbage collection refused: %s", reason)
    return {"status": "refused", "reason": reason}


class TimerHandle:
    def __init__(self, thread: threading.Thread, stop: threading.Event) -> None:
        self.thread, self.stop_event = thread, stop

    def stop(self) -> None:
        self.stop_event.set()
        self.thread.join(timeout=5)


def verify(
    state_dir: Path, *, trigger: str = "manual", now: datetime | None = None, full: bool = False
):
    """Verify every backup with restore's validation and receipt the result.

    A plan reads only the bundles whose verdict matters, so a young bundle that rotted would
    never show there; this sweep is how it becomes visible (status reports it). A bundle that
    verified within the policy's verify interval and is unchanged on disk is not hashed again
    unless ``full`` is set; the receipt counts how many were hashed and how many remembered."""
    from .storage_retention_backups import verify_all

    policy = load_policy(state_dir)
    if policy is None or policy.backup_root is None:
        raise RetentionError("no backup_root is configured")
    started = now or _now()
    run_id = uuid.uuid4().hex
    root = Path(policy.backup_root)
    cache = verify_cache(state_dir, policy, started)
    if full:
        cache.clear()  # nothing is trusted; every success is remembered afresh
    from .storage_retention_pacing import pacer_for, pacing

    with pacing(pacer_for(state_dir, policy)):  # paced while work is live, like a prune
        result = verify_all(root, cache)
    try:
        cache.keep_only(os.listdir(root))
    except OSError:
        pass
    cache.save()
    result.update(cache.stats(), full=full)
    receipt = {
        "run_id": run_id,
        "started_at": started.isoformat(),
        "finished_at": _now().isoformat(),
        "mode": "verify",
        "trigger": trigger,
        "status": "failed" if "error" in result else "complete",
        **result,
    }
    moment = started.astimezone(UTC)
    directory = receipt_dir(state_dir)
    name = f"{moment.strftime('%Y%m%dT%H%M%S%f')}Z-{run_id}{VERIFY_SUFFIX}"
    _write_receipt(directory, name, receipt)
    # About one a day: keep the newest few, so sweeps do not pile up beside plan receipts.
    for old in sorted(directory.glob(f"*{VERIFY_SUFFIX}"), reverse=True)[VERIFY_KEEP:]:
        old.unlink(missing_ok=True)
    return receipt


def _verify_due(state_dir: Path, policy: RetentionPolicy, now: datetime) -> bool:
    if policy.backup_root is None:
        return False
    try:
        newest = sorted(receipt_dir(state_dir).glob(f"*{VERIFY_SUFFIX}"), reverse=True)[:3]
    except OSError:
        return True
    for path in newest:  # a damaged newest receipt falls back to the one before it
        try:
            done = datetime.fromisoformat(json.loads(path.read_text())["finished_at"])
            return (now - done).total_seconds() >= policy.backup_verify_interval_hours * 3600
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return True


def _deleted(part: object) -> bool:
    """A scheduled-pass prune summary that deleted at least one backup."""
    if not isinstance(part, dict):
        return False
    try:
        return int(part.get("deleted") or 0) > 0
    except (TypeError, ValueError):
        return False


def tick(
    state_dir: Path, last_dry_digest: str | None, stop: threading.Event | None = None
) -> str | None:
    """One timer pass. Reports a changed dry-run plan; applies only when ``auto_apply`` is set."""
    policy = load_policy(state_dir)
    if policy is None:
        return last_dry_digest
    try:
        if _verify_due(state_dir, policy, _now()):
            verify(state_dir, trigger="timer")
    except Exception as error:  # noqa: BLE001 - a failing sweep must never block the plan
        log.error("storage retention sweep failed: %s", loop_error_label(error))
    pruned = False
    if scheduled_enabled(policy):
        try:
            from . import backup_schedule

            scheduled = backup_schedule.scheduled_pass(state_dir, trigger="timer", stop=stop)
            # Only a prune that deleted something counts: a no-op or refused prune must not
            # keep the disk-pressure step out for the hour (ADR 0289).
            pruned = isinstance(scheduled, dict) and (
                _deleted(scheduled.get("retention")) or _deleted(scheduled.get("room_prune"))
            )
        except Exception as error:  # noqa: BLE001 - a failing backup must never block the plan
            log.error("scheduled backup pass failed: %s", type(error).__name__)
    # Every tick, not only backup passes: prune backups when free space is below the
    # policy's threshold (ADR 0289). At most one prune per tick; never raises.
    from .storage_retention_pressure import pressure_pass

    pressure_pass(state_dir, policy, stop=stop, pruned_this_tick=pruned)
    finish_leftover_deletions(state_dir, policy)
    plan = build_plan(state_dir, policy, min_current_main=timer_min_current(policy))
    if not plan.deletions():
        # Segments are not in the plan: an apply of the empty plan collects them.
        found = segment_gc(state_dir, apply=False) if policy.auto_apply else None
        if not (found and found.get("unreferenced")):
            return None
    if policy.auto_apply:
        run(state_dir, mode="apply", trigger="timer", expect_plan_digest=plan.digest())
        return None
    if plan.digest() != last_dry_digest:
        run(state_dir, mode="dry_run", trigger="timer")
    return plan.digest()


def finish_leftover_deletions(state_dir: Path, policy: RetentionPolicy) -> list[str]:
    """Finish a ``*.deleting`` bundle a stopped pass left, on an ordinary tick too (not only an
    apply or a pressure pass). Such a bundle is never listed, so this frees space only; it runs
    under the same maintenance and pass locks as a delete, is skipped when either is busy,
    and never raises. Returns the names removed."""
    if policy.backup_root is None:
        return []
    from . import maintenance_lock
    from .storage_retention_backups import finish_deleting

    try:
        with ExitStack() as stack:
            try:
                stack.enter_context(maintenance_lock.shared(state_dir))
            except maintenance_lock.MaintenanceBusy:
                return []
            try:
                stack.enter_context(pass_lock(state_dir))
            except BlockingIOError:
                return []
            finished = finish_deleting(Path(policy.backup_root))
    except Exception as error:  # noqa: BLE001 - a leftover must never block the plan
        log.error("unfinished backup deletion failed: %s", loop_error_label(error))
        return []
    if finished:
        log.info("finished %d unfinished backup deletion(s)", len(finished))
    return finished


# While waiting out the interval, the timer looks at the policy file this often (ADR 0289).
POLICY_POLL_SECONDS: float = 30


def _policy_signature(state_dir: Path) -> tuple[int, int, int] | None:
    """Identity of the policy file (in-place write, rename or removal all change it).

    Limit: a same-size in-place rewrite inside one filesystem timestamp tick is not noticed;
    the next interval tick still picks it up.
    """
    try:
        info = (state_dir / POLICY_FILE).stat()
    except OSError:
        return None
    return (info.st_mtime_ns, info.st_size, info.st_ino)


def _wait(state_dir: Path, stop: threading.Event, interval: float, seen: object) -> None:
    """Wait ``interval`` seconds, returning early on stop or when the policy file changed."""
    deadline = time.monotonic() + interval
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or stop.wait(min(POLICY_POLL_SECONDS, remaining)):
            return
        if _policy_signature(state_dir) != seen:
            log.info("storage retention policy changed; running a pass now")
            return


def first_tick_delay(state_dir: Path, free_bytes: Callable[[], int] | None = None) -> float:
    """Seconds the first tick after start waits: none when free space on the backup filesystem
    is below ``disk_warn_free_bytes`` (or cannot be read), else ``FIRST_TICK_DELAY_SECONDS``, so
    a restart's start-up (campaigns resuming) does not meet a heavy pass in its first minute."""
    from .storage_retention_pacing import FIRST_TICK_DELAY_SECONDS

    try:
        policy = load_policy(state_dir)
    except RetentionError:
        return FIRST_TICK_DELAY_SECONDS
    if policy is None or policy.backup_root is None:
        return FIRST_TICK_DELAY_SECONDS
    try:
        free = int((free_bytes or free_space_reader(policy))())
    except Exception:  # noqa: BLE001 - an unreadable disk is treated as low: run at once
        return 0.0
    return 0.0 if free < policy.disk_warn_free_bytes else FIRST_TICK_DELAY_SECONDS


def lower_thread_priority(niceness: int = 10) -> bool:
    """Lower this thread's CPU priority on Linux (best effort, never fatal)."""
    setpriority = getattr(os, "setpriority", None)
    native = getattr(threading, "get_native_id", None)
    if setpriority is None or native is None or not hasattr(os, "PRIO_PROCESS"):
        return False
    try:
        setpriority(os.PRIO_PROCESS, native(), niceness)  # Linux: per thread
    except (OSError, ValueError):
        return False
    return True


def start_background(
    state_dir: Path, *, free_bytes: Callable[[], int] | None = None
) -> TimerHandle:
    """Control-plane timer; the interval is read from the policy each pass, and a policy edit
    starts the next pass early (one extra pass per edit). The first pass waits
    ``first_tick_delay`` after start; the thread runs at a lower CPU priority."""
    stop = threading.Event()

    def loop() -> None:
        import sys

        if sys.platform.startswith("linux"):
            lower_thread_priority()
        if stop.wait(first_tick_delay(state_dir, free_bytes)):
            return
        digest: str | None = None  # kept across an early pass: an unchanged plan is not re-sent
        while not stop.is_set():
            interval = 3600
            # Before the load: an edit made while this pass runs is caught on the first poll.
            seen = _policy_signature(state_dir)
            try:
                policy = load_policy(state_dir)
                interval = policy.timer_interval_seconds if policy else interval
                digest = tick(state_dir, digest, stop)
            except Exception as error:  # noqa: BLE001 - keep the timer alive, log no payloads
                log.error("storage retention pass failed: %s", loop_error_label(error))
            _wait(state_dir, stop, interval, seen)

    thread = threading.Thread(target=loop, name="storage-retention", daemon=True)
    thread.start()
    return TimerHandle(thread, stop)


__all__ = [
    "RetentionError",
    "build_plan",
    "timer_min_current",
    "load_policy",
    "policy_digest",
    "run",
    "verify",
    "start_background",
    "tick",
]
