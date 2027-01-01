"""Operator plan file for ``tessera deploy-upgrade`` (checked upgrade).

A closed, owner-only (0600) absolute JSON file that names the state, backup and receipt
directories, the services to restart and how to check each one is healthy again. A plan
holds no secrets. Service commands are argv lists run without a shell. Every load failure
names the field location only and never echoes a value from the file.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

from .deploy_service_state import UNIT_PATTERN

PLAN_SCHEMA = "tessera.deploy-upgrade-plan.v1"
RESULT_OK = "ok"
# The upgrade finished, but a running service is not proven to run the release.
RESULT_OK_WITH_WARNINGS = "ok_with_warnings"
# The receipt results of an upgrade that finished.
SUCCESS_RESULTS = frozenset({RESULT_OK, RESULT_OK_WITH_WARNINGS})
# The floor of verified restorable automatic backups a deploy always leaves, and the default.
MIN_KEEP_AUTO_BACKUPS = 2
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_Path = Annotated[str, StringConstraints(min_length=1, max_length=4096)]
_Revision = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{40}$")]
_ServiceName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,31}$")]
_Argv = Annotated[
    list[Annotated[str, StringConstraints(min_length=1, max_length=512)]],
    Field(min_length=1, max_length=16),
]


class PlanError(ValueError):
    """The plan file is unusable; the message never contains a value from the file."""


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, populate_by_name=True)


def _absolute(value: str) -> str:
    path = Path(value)
    if "\0" in value or not path.is_absolute() or ".." in path.parts:
        raise ValueError("absolute path required")
    return value


def _canonical(value: str) -> str:
    """The path with ``..`` and trailing slashes folded and, when it exists, symlinks resolved,
    so two spellings of one directory compare equal. The path need not exist."""
    normal = os.path.normpath(value)
    try:
        return str(Path(normal).resolve())
    except (OSError, RuntimeError):
        return normal


def _argv(value: list[str]) -> list[str]:
    if any("\0" in item for item in value):
        raise ValueError("argv item")
    first = value[0]
    if not first.startswith("/") and "/" in first:
        raise ValueError("argv command must be an absolute path or a bare name")
    return value


class HealthFile(_Closed):
    kind: Literal["file"]
    path: _Path
    max_age_seconds: Annotated[int, Field(ge=5, le=86400)]

    _path = field_validator("path")(_absolute)


class HealthHttp(_Closed):
    kind: Literal["http"]
    url: Annotated[str, StringConstraints(min_length=1, max_length=2048)]
    timeout_seconds: Annotated[int, Field(ge=1, le=60)] = 5

    @field_validator("url")
    @classmethod
    def _loopback_url(cls, value: str) -> str:
        if "?" in value or "#" in value or "\0" in value:
            raise ValueError("url")
        parts = urlsplit(value)
        try:
            port = parts.port
            host = parts.hostname
        except ValueError:
            raise ValueError("url") from None
        if (
            parts.scheme != "http"
            or host not in _LOOPBACK_HOSTS
            or port is None
            or "@" in parts.netloc
            or not parts.path.startswith("/")
        ):
            raise ValueError("url")
        return value


class ConfigCheck(_Closed):
    """How a service is started, so the preflight can run its own ``--check-config`` (ADR 0214).

    ``args`` are the service's arguments as its unit passes them, without ``--check-config``."""

    program: Literal["serve", "salad-executor", "salad-guardian"]
    args: Annotated[
        list[Annotated[str, StringConstraints(max_length=512)]], Field(max_length=64)
    ] = []

    @field_validator("args")
    @classmethod
    def _plain_args(cls, value: list[str]) -> list[str]:
        if any("\0" in item or item == "--check-config" for item in value):
            raise ValueError("argument")
        return value


class ReleaseLink(_Closed):
    """The symlink services run the release through, and the release directory it must name.

    What is on disk is checked by the preflight (and again at the switch), not here: a rollback
    loads the same plan after the release directory may be gone."""

    link: _Path
    target: _Path

    _paths = field_validator("link", "target")(_absolute)

    @model_validator(mode="after")
    def _target_outside_link(self) -> ReleaseLink:
        link = Path(os.path.normpath(self.link))
        if Path(os.path.normpath(self.target)).is_relative_to(link):
            raise ValueError("target must not be the link or below it")
        return self


class Service(_Closed):
    name: _ServiceName
    restart_argv: _Argv
    stop_argv: _Argv | None = None
    # False only when the operator declares the service never writes the control database;
    # otherwise a service without a stop_argv blocks execute (ADR 0099).
    writes_state: bool = True
    # A virtualenv directory this service runs from. deploy-upgrade reinstalls the deployed
    # release into it after the stop and before the restart (ADR 0161).
    venv: _Path | None = None
    # The systemd unit this service is, when ``restart_argv`` is not a plain
    # ``systemctl restart UNIT``. Its process is checked after the restart.
    unit: Annotated[str, StringConstraints(pattern=UNIT_PATTERN)] | None = None
    health: Annotated[HealthFile | HealthHttp, Field(discriminator="kind")]
    # Optional: the program and arguments this service starts with. The preflight (and the
    # post-install smoke check) runs its ``--check-config`` under this release.
    config_check: ConfigCheck | None = None
    # True when the service reads files (such as web assets) through ``release_link`` once, at its
    # start: it must have been started after the link was switched.
    serves_assets: bool = False
    health_wait_seconds: Annotated[int, Field(ge=5, le=900)] = 120
    command_timeout_seconds: Annotated[int, Field(ge=5, le=300)] = 60

    _venv = field_validator("venv")(lambda value: None if value is None else _absolute(value))

    @field_validator("restart_argv", "stop_argv")
    @classmethod
    def _plain_argv(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else _argv(value)


class UpgradePlan(_Closed):
    schema_id: Annotated[str, Field(alias="schema")]
    state_dir: _Path
    # More state directories (for example the local control plane's own) backed up and migrated
    # after the main one, in order. Their services must be listed in ``services`` so they are
    # stopped.
    extra_state_dirs: Annotated[list[_Path], Field(max_length=4)] = []
    backup_dir: _Path
    receipt_dir: _Path
    max_backup_bytes: int | None = None
    # How many of the newest verified restorable automatic backups in ``backup_dir`` stay after a
    # healthy upgrade; older automatic ones are removed. ``--keep-auto-backups`` overrides it.
    keep_auto_backups: Annotated[int, Field(ge=MIN_KEEP_AUTO_BACKUPS)] = MIN_KEEP_AUTO_BACKUPS
    # "full" (default): always copy. "auto" (opt-in, or ``--auto-backup`` for one run): when
    # the stored schema already equals the new release's and a verified scheduled backup
    # (ADR 0285) is at most ``scheduled_backup_max_age_hours`` old, take the lightweight
    # checkpoint (WAL empty, header and size, optional quick_check, schema digest) instead of
    # copying the database; anything in doubt falls back to the full backup (ADR 0297).
    # ``--full-backup`` forces "full" for one run.
    backup_mode: Literal["auto", "full"] = "full"
    checkpoint_quick_check: bool = True
    scheduled_backup_max_age_hours: Annotated[int, Field(ge=1, le=336)] = 26
    source_revision: _Revision | None = None
    # Focused tests for the upgrade range (from_revision..source_revision), run in the preflight
    # from the repository checkout at repo_root (default: the working directory).
    from_revision: _Revision | None = None
    focused_tests: bool = False
    focused_tests_jobs: Annotated[int, Field(ge=1, le=4)] = 2
    repo_root: _Path | None = None
    # What is pip-installed into each service venv: a checkout or built wheel path (default:
    # repo_root). Required when any service declares a venv.
    install_source: _Path | None = None
    # The virtualenv every service runs from unless it names its own ``venv``.
    service_venv: _Path | None = None
    # Optional workspace packages (``packages/*``) to install into every service venv although
    # they are not installed there yet. The ones already installed are always reinstalled.
    install_optional_packages: Annotated[
        list[Annotated[str, StringConstraints(pattern=r"^tessera-[a-z0-9]+(-[a-z0-9]+)*$")]],
        Field(max_length=64),
    ] = []
    # Opt-out: go on although a service runs from a virtualenv this plan does not install and
    # that does not hold the release. Without it the preflight refuses.
    allow_undeclared_venvs: bool = False
    # Running tessera units this plan leaves out on purpose, such as a Salad guardian or executor
    # restarted in its own deploy. When the plan replaces the code one runs, or it already runs
    # older code, the preflight refuses unless ``allow_stale_units`` is also set.
    units_not_restarted: Annotated[
        list[Annotated[str, StringConstraints(pattern=UNIT_PATTERN)]], Field(max_length=32)
    ] = []
    # Opt-in: go on although a unit named in ``units_not_restarted`` keeps running older code. It
    # is a warning and the receipt's result is ``ok_with_warnings``.
    allow_stale_units: bool = False
    # The agent host's copy of the platform manifest. Regenerated with the installed release
    # before the restart. Default: the ``--manifest`` file of the plan's agent host unit, if any;
    # ``false`` leaves the file alone.
    agent_manifest: _Path | Literal[False] | None = None
    # Optional: the release symlink, switched after the installs and before the first restart.
    # Without it this command leaves any such link to the operator.
    release_link: ReleaseLink | None = None
    venv_install_timeout_seconds: Annotated[int, Field(ge=30, le=1800)] = 600
    executor_configs: Annotated[list[_Path], Field(max_length=4)] = []
    live_configs: Annotated[list[_Path], Field(max_length=4)] = []
    providers_file: _Path | None = None
    services: Annotated[list[Service], Field(min_length=1, max_length=16)]
    smoke_cpu: bool = False
    # How long the services are expected to stay stopped. An active execution lease that would
    # expire within this time lapses during the stop (the executor renews to 150 s and cannot
    # renew while stopped), so the run refuses. Recorded stops took 20 s to 3.5 min; 120 s
    # covers a typical stop-install-start and is below the 150 s lease, so it passes only when
    # every lease was just renewed. Set 150 or more to refuse whenever any lease is held.
    expected_downtime_seconds: Annotated[int, Field(ge=5, le=3600)] = 120
    # Opt-in (ADR 0297): a plan whose every service is positively recognised as not the guardian
    # (named "control" or "salad-executor", config_check.program not "salad-guardian", no
    # guardian unit or name in its commands) may run while Salad attempts execute: the guardian
    # keeps every frame and the restarted executor re-adopts each live-check child from its
    # marker (ADR 0242). The lease-lapse gate still applies. Any other service: still refused.
    readopt_executing_salad: bool = False

    @field_validator(
        "state_dir",
        "backup_dir",
        "receipt_dir",
        "providers_file",
        "repo_root",
        "install_source",
        "service_venv",
        "agent_manifest",
    )
    @classmethod
    def _absolute_path(cls, value: str | Literal[False] | None) -> str | Literal[False] | None:
        return _absolute(value) if isinstance(value, str) else value

    @field_validator("extra_state_dirs")
    @classmethod
    def _absolute_state_dirs(cls, value: list[str]) -> list[str]:
        for item in value:
            _absolute(item)
        return value

    @model_validator(mode="after")
    def _distinct_state_dirs(self) -> UpgradePlan:
        dirs = [_canonical(str(d)) for d in (self.state_dir, *self.extra_state_dirs)]
        if len(set(dirs)) != len(dirs):
            raise ValueError("state directories must be distinct")
        return self

    @field_validator("executor_configs", "live_configs")
    @classmethod
    def _absolute_paths(cls, value: list[str]) -> list[str]:
        for item in value:
            _absolute(item)
        return value

    @field_validator("max_backup_bytes")
    @classmethod
    def _backup_bound(cls, value: int | None) -> int | None:
        from .recovery import backup_byte_limit
        from .store import StoreError

        try:
            backup_byte_limit(value)
        except StoreError:
            raise ValueError("backup byte limit") from None
        return value

    @model_validator(mode="after")
    def _distinct_services(self) -> UpgradePlan:
        names = [service.name for service in self.services]
        if len(set(names)) != len(names):
            raise ValueError("service names must be distinct")
        return self

    @model_validator(mode="after")
    def _asset_services(self) -> UpgradePlan:
        if self.release_link is None and any(s.serves_assets for s in self.services):
            raise ValueError("serves_assets needs release_link")
        return self

    @model_validator(mode="after")
    def _venv_source(self) -> UpgradePlan:
        if self.venvs and (self.install_source or self.repo_root) is None:
            raise ValueError("service venv needs install_source or repo_root")
        if self.install_optional_packages and not self.venvs:
            raise ValueError("install_optional_packages needs a service venv")
        return self

    @model_validator(mode="after")
    def _focused_range(self) -> UpgradePlan:
        if self.focused_tests and (self.from_revision is None or self.source_revision is None):
            raise ValueError("focused_tests needs from_revision and source_revision")
        return self

    @property
    def venvs(self) -> tuple[str, ...]:
        """Distinct service venv directories, in service order."""
        return tuple(dict.fromkeys(v for v in map(self.venv_of, self.services) if v))

    def venv_of(self, service: Service) -> str | None:
        """The virtualenv ``service`` is declared to run from."""
        return service.venv or self.service_venv

    @property
    def release_source(self) -> str | None:
        return self.install_source or self.repo_root

    @property
    def service_names(self) -> tuple[str, ...]:
        return tuple(service.name for service in self.services)


def _location(error: ValidationError) -> str:
    locations = []
    for item in error.errors(include_input=False, include_url=False):
        parts = item["loc"][:-1] if item["type"] == "extra_forbidden" else item["loc"]
        loc = ".".join(str(part) for part in parts) or "plan"
        if item["type"] == "extra_forbidden":
            loc += " (unknown key)"
        if loc not in locations:
            locations.append(loc)
    return ", ".join(locations[:8])


def load_plan(path: Path | str) -> UpgradePlan:
    """Closed, owner-only absolute plan file; failures name a field, never a value."""
    from .salad_live_check import _private_bytes
    from .salad_workload_jwt import strict_json

    try:
        raw = _private_bytes(path, 65536)
    except (OSError, ValueError):
        raise PlanError(
            "Upgrade plan must be an absolute, owner-only (0600) regular file of at most "
            "65536 bytes."
        ) from None
    try:
        document = strict_json(raw)
    except ValueError:
        raise PlanError("Upgrade plan is not strict JSON (duplicate keys are refused).") from None
    try:
        plan = UpgradePlan.model_validate(document)
    except ValidationError as error:
        raise PlanError(f"Upgrade plan is invalid at: {_location(error)}.") from None
    if plan.schema_id != PLAN_SCHEMA:
        raise PlanError(f"Upgrade plan schema must be {PLAN_SCHEMA}.")
    return plan


__all__ = [
    "MIN_KEEP_AUTO_BACKUPS",
    "PLAN_SCHEMA",
    "RESULT_OK",
    "RESULT_OK_WITH_WARNINGS",
    "SUCCESS_RESULTS",
    "ConfigCheck",
    "HealthFile",
    "HealthHttp",
    "PlanError",
    "ReleaseLink",
    "Service",
    "UpgradePlan",
    "load_plan",
]
