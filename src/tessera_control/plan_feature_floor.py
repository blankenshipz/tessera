"""The oldest schema a state directory may be rolled back to.

Some features are one-way doors: once their rows or locked plans exist, a release from before
the feature drops the record or can no longer read the plan (which makes every plan seal
unreadable). ``tessera deploy-rollback`` therefore refuses a snapshot whose schema version is
below the recorded floor, with the code ``rollback_below_plan_feature_floor``.

The floor has two sources and the higher one binds:

* a private file in the state directory, ``plan-feature-floor.json``, which only ever rises. A
  rollback replaces the database, not this file, so the floor outlives the rows;
* the live database, so a database whose rows predate the file is protected too. It is read
  without writing, with one exception: a writer killed mid-transaction (a crashed migration, a
  core reason to roll back) leaves a hot rollback journal, which a read-only connection cannot
  read past. SQLite is then asked to restore the last committed state, as any writer would.

Either source fails closed when it exists but cannot be read
(``plan_feature_floor_unreadable``). There is no table and no schema version for this.
"""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import stat
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

FLOOR_FILE_NAME = "plan-feature-floor.json"
FLOOR_SCHEMA = "tessera.plan-feature-floor.v1"
ROLLBACK_BELOW_FLOOR = "rollback_below_plan_feature_floor"
FLOOR_UNREADABLE = "plan_feature_floor_unreadable"
_MAX_FILE_BYTES = 65536
_BUSY_SECONDS = 5.0

# One-way-door feature -> the first schema version whose release can read it. Append only: a
# recorded name must keep its meaning.
FEATURE_FLOORS: dict[str, int] = {
    # ADR 0343: a holdout claim opened with a typed statistic, and a locked plan declaring one.
    "holdout_statistic_json": 101,
    "sealed_plan_statistic": 101,
    # ADR 0344: the append-only record of gate computes; dropping it resets the looks count.
    "attempt_score_computes": 102,
    # ADR 0344 and ADR 0345: plan keys that change no table but that an older plan model
    # refuses. Both were first released with schema 102.
    "sealed_plan_prerequisites": 102,
    "sealed_plan_connectors": 102,
    # Schema 103: a voided claim, and a claim carrying its release stamp. The 102 claims table
    # has neither.
    "holdout_claim_voided": 103,
    "holdout_claim_released": 103,
    # Plan terms first released with schema 103, which an older plan model refuses. They keep
    # their floor once core enforces them (``plan_enforcement``).
    "sealed_plan_cost": 103,
    "sealed_plan_stress": 103,
    "sealed_plan_capacity": 103,
    "sealed_plan_min_dsr_probability": 103,
    "sealed_plan_effective_trials": 103,
    "sealed_plan_concentration": 103,
    "sealed_plan_trial_count": 103,
    "sealed_plan_gate_card": 103,
    "sealed_plan_data_contract": 103,
    # Also covers the planned_test and diebold_mariano criteria, which need an allocation.
    "sealed_plan_error_budget_allocation": 103,
}
# (feature, path inside a locked version's extension)
_PLAN_KEYS = (
    ("sealed_plan_statistic", ("sealed_holdout", "statistic")),
    ("sealed_plan_connectors", ("sealed_holdout", "connectors")),
    ("sealed_plan_prerequisites", ("scoring", "prerequisites")),
    ("sealed_plan_cost", ("scoring", "cost")),
    ("sealed_plan_stress", ("scoring", "stress")),
    ("sealed_plan_capacity", ("scoring", "capacity")),
    ("sealed_plan_min_dsr_probability", ("scoring", "min_dsr_probability")),
    ("sealed_plan_effective_trials", ("scoring", "effective_trials")),
    ("sealed_plan_concentration", ("scoring", "concentration")),
    ("sealed_plan_gate_card", ("sealed_holdout", "gate_card")),
    ("sealed_plan_data_contract", ("data_contract",)),
    ("sealed_plan_error_budget_allocation", ("error_budget_allocation",)),
)


class PlanFeatureFloorViolation(ValueError):
    """A rollback refused by the floor, with a machine-readable ``code``. Names no path."""

    def __init__(self, detail: str, code: str = ROLLBACK_BELOW_FLOOR) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class FeatureFloor:
    min_schema_version: int = 0
    features: tuple[str, ...] = ()

    def merged(self, other: FeatureFloor) -> FeatureFloor:
        return FeatureFloor(
            max(self.min_schema_version, other.min_schema_version),
            tuple(sorted({*self.features, *other.features})),
        )


def _unreadable(detail: str) -> PlanFeatureFloorViolation:
    return PlanFeatureFloorViolation(detail, FLOOR_UNREADABLE)


# -- the recorded file -----------------------------------------------------------------------


def read_plan_feature_floor(state_dir: Path) -> FeatureFloor:
    """The recorded floor; an empty one when none was recorded."""
    problem = _unreadable("the recorded plan-feature floor cannot be read")
    try:
        descriptor = os.open(Path(state_dir) / FLOOR_FILE_NAME, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return FeatureFloor()
    except OSError:
        raise problem from None
    try:
        with os.fdopen(descriptor, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise problem
            raw = handle.read(_MAX_FILE_BYTES + 1)
        document = json.loads(raw) if len(raw) <= _MAX_FILE_BYTES else None
    except (OSError, ValueError):
        raise problem from None
    if not isinstance(document, dict) or document.get("schema") != FLOOR_SCHEMA:
        raise problem
    version, features = document.get("min_schema_version"), document.get("features")
    if (
        type(version) is not int
        or version < 0
        or not isinstance(features, list)
        or not all(isinstance(name, str) for name in features)
    ):
        raise problem
    # A name this release does not know was recorded by a newer one: its version still binds.
    return FeatureFloor(version, tuple(sorted(set(features))))


@contextmanager
def _directory_lock(state_dir: Path) -> Iterator[None]:
    """Serialise writers on the directory itself, so read-then-replace never lowers the floor."""
    descriptor = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def record_plan_feature_floor(
    state_dir: Path, *, min_schema_version: int, features: Iterable[str]
) -> FeatureFloor:
    """Raise the recorded floor to cover ``min_schema_version`` and ``features``; return it.

    Monotonic: a lower version or fewer features never lower what is recorded. The file is
    replaced atomically and is owner-only. An unreadable file is refused, never overwritten."""
    from .deploy_check import write_private_json

    names = tuple(sorted(set(features)))
    unknown = [name for name in names if name not in FEATURE_FLOORS]
    if unknown:
        raise ValueError(f"unknown plan features: {', '.join(unknown)}")
    if type(min_schema_version) is not int or min_schema_version < 0:
        raise ValueError("min_schema_version must be a non-negative integer")
    asked = FeatureFloor(
        max([min_schema_version, *(FEATURE_FLOORS[name] for name in names)]), names
    )
    state_dir = Path(state_dir)
    with _directory_lock(state_dir):
        recorded = read_plan_feature_floor(state_dir)
        merged = recorded.merged(asked)
        if merged != recorded:
            write_private_json(
                state_dir / FLOOR_FILE_NAME,
                {
                    "schema": FLOOR_SCHEMA,
                    "min_schema_version": merged.min_schema_version,
                    "features": list(merged.features),
                },
            )
    return merged


# -- the live database -------------------------------------------------------------------------


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


def _plan_value(extension: Any, path: tuple[str, ...]) -> Any:
    """The value at ``path``, or ``None`` when any part of it is unset."""
    value = extension
    for key in path:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def _plan_features(content_json: str) -> set[str]:
    """The one-way-door keys a locked experiment version sets, in any module's extension. Read
    from the stored JSON, not through the owning module, which may not be installed here."""
    extensions = json.loads(content_json).get("extensions") or {}
    found = set()
    for extension in extensions.values():
        for feature, path in _PLAN_KEYS:
            if _plan_value(extension, path) is not None:
                found.add(feature)
        # ``scoring.declarations`` is older; only this kind of entry is new.
        declarations = _plan_value(extension, ("scoring", "declarations"))
        if isinstance(declarations, list) and any(
            _plan_value(item, ("kind",)) == "trial_count" for item in declarations
        ):
            found.add("sealed_plan_trial_count")
    return found


def _features_in_use(connection: sqlite3.Connection) -> set[str]:
    found: set[str] = set()
    claim_columns = _columns(connection, "campaign_holdout_claims")
    if (
        "statistic_json" in claim_columns
        and connection.execute(
            "SELECT 1 FROM campaign_holdout_claims WHERE statistic_json IS NOT NULL LIMIT 1"
        ).fetchone()
    ):
        found.add("holdout_statistic_json")
    if "released_at" in claim_columns:  # the schema 103 claims table
        for feature, condition in (
            ("holdout_claim_voided", "status = 'voided'"),
            ("holdout_claim_released", "released_at IS NOT NULL"),
        ):
            if connection.execute(
                f"SELECT 1 FROM campaign_holdout_claims WHERE {condition} LIMIT 1"
            ).fetchone():
                found.add(feature)
    if (
        _columns(connection, "research_attempt_score_computes")
        and connection.execute("SELECT 1 FROM research_attempt_score_computes LIMIT 1").fetchone()
    ):
        found.add("attempt_score_computes")
    if _columns(connection, "experiment_definition_versions"):
        # Superseded versions count: a locked version is permanent and its seals still bind.
        for (content,) in connection.execute(
            "SELECT content_json FROM experiment_definition_versions WHERE status='locked'"
        ):
            found |= _plan_features(content)
    return found


def _read_features(path: Path) -> set[str]:
    """Read-only. This also reads frames that are only in a ``-wal`` file, including one a crash
    left behind: SQLite rebuilds the WAL index without writing the database."""
    uri = path.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=_BUSY_SECONDS)) as db:
        return _features_in_use(db)


def _is_locked(error: Exception) -> bool:
    code = getattr(error, "sqlite_errorcode", None) or 0
    return code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def _recover_hot_journal(path: Path) -> None:
    """Let SQLite roll an interrupted transaction back to the last committed state.

    The exclusive lock proves no live process holds the database; it is the same step the
    rollback itself takes in ``deploy_upgrade._database_in_use``."""
    uri = path.as_uri() + "?mode=rw"  # never creates a database
    with closing(sqlite3.connect(uri, uri=True, timeout=_BUSY_SECONDS, isolation_level=None)) as db:
        db.execute("BEGIN EXCLUSIVE")
        db.execute("ROLLBACK")


def inspect_database_feature_floor(database_path: Path) -> FeatureFloor:
    """The floor the database's own rows need. A missing database needs none; one that exists
    but cannot be read is refused. Writes nothing, except to recover a hot rollback journal."""
    path = Path(database_path).absolute()
    if not path.exists():
        return FeatureFloor()
    hot_journal = False
    try:
        try:
            features = _read_features(path)
        except sqlite3.Error as error:
            # SQLite's own finding that the journal is hot: present, valid and with no live
            # writer. A journal file merely existing would not show that.
            if getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_READONLY_ROLLBACK:
                raise
            hot_journal = True
            _recover_hot_journal(path)
            features = _read_features(path)
    except (sqlite3.Error, ValueError, TypeError, AttributeError) as error:
        if _is_locked(error):
            detail = "the control database is locked by another process; stop the services first"
        elif hot_journal:
            detail = (
                "the control database holds an interrupted transaction that could not be rolled "
                "back; keep the database and its -journal file together and in place, and check "
                "free space and permissions"
            )
        else:
            detail = (
                "the control database cannot be read for one-way features; check that it is "
                "undamaged and that this user can read it"
            )
        raise _unreadable(detail) from None
    return FeatureFloor(
        max((FEATURE_FLOORS[name] for name in features), default=0), tuple(sorted(features))
    )


def record_database_feature_floor(state_dir: Path) -> FeatureFloor:
    """Record what the state's database uses now. Writes nothing when it uses no one-way
    feature."""
    from .store import DATABASE_NAME

    found = inspect_database_feature_floor(Path(state_dir) / DATABASE_NAME)
    if not found.features:
        return found
    return record_plan_feature_floor(
        state_dir, min_schema_version=found.min_schema_version, features=found.features
    )


# -- the check ---------------------------------------------------------------------------------


def check_rollback_feature_floor(
    state_dir: Path, target_schema_version: int | None, *, database_path: Path | None = None
) -> FeatureFloor:
    """Raise ``PlanFeatureFloorViolation`` when the target is below the floor.

    ``database_path`` adds the live database's own rows to the recorded floor. An unknown
    target (``None``, or not an integer) is below any floor."""
    floor = read_plan_feature_floor(state_dir)
    if database_path is not None:
        floor = floor.merged(inspect_database_feature_floor(database_path))
    known = type(target_schema_version) is int
    if floor.min_schema_version and (not known or target_schema_version < floor.min_schema_version):
        target = f"schema {target_schema_version}" if known else "of unknown schema"
        raise PlanFeatureFloorViolation(
            f"the snapshot is {target}, but this state needs schema "
            f"{floor.min_schema_version} or later (in use: "
            f"{', '.join(floor.features) or 'recorded floor'}); nothing was changed"
        )
    return floor


def check_deploy_rollback(plan_path: Path, receipt_path: Path) -> None:
    """The floor check for ``tessera deploy-rollback``, before the rollback itself runs.

    A plan or receipt that does not verify, or a receipt with no snapshot to roll back to, is
    left for the rollback to refuse in its own words."""
    from . import deploy_upgrade
    from .deploy_upgrade_plan import PlanError, load_plan

    try:
        plan = load_plan(plan_path)
        backup: dict[str, Any] = deploy_upgrade._load_deploy_receipt(receipt_path)["backup"]
    except (PlanError, deploy_upgrade.RollbackRefused):
        return
    if backup.get("kind") != "pre-migration-snapshot":
        return
    state_dir = Path(plan.state_dir)
    check_rollback_feature_floor(
        state_dir,
        backup.get("schema_version"),
        database_path=state_dir / deploy_upgrade.DATABASE_NAME,
    )
