"""Private operator config for the data API: ``research-data.json`` (ADR 0199).

It lives in the state directory next to the other operator files, is never returned to an
agent, and may only narrow what a connector declares::

    {
      "data_root": "/srv/tessera-data",
      "daily_cost_cents_max": 0,
      "connectors": {
        "fred.alfred": {
          "secrets": {"api_key": "credential-ref:fred-api-key"},
          "settings": {},
          "max_runs_per_day": 2
        }
      }
    }

An optional ``"storage"`` block picks a storage provider (``storage_providers``);
without it rows, custody and cuts stay garage-local files under ``data_root``::

    "storage": {"provider": "cloudflare.r2", "settings": {"bucket": "b"},
                "secrets": {"secret_access_key": "credential-ref:r2-secret"}}

Storage settings are non-secret and may not hold a secret-looking key; secrets are refs only.

``credential-ref:<name>`` resolves to the file ``research-data-secrets/<name>`` in the state
directory (directory 0700, file 0600, no symlinks). Secret values go only to the connector's
``from_operator`` and to the kit's redaction list; they are never stored, logged, journaled
or returned. Without the file the data API lists connectors but runs nothing.
"""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from typing import Annotated, Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
)

CONFIG_FILE = "research-data.json"
SECRETS_DIR = "research-data-secrets"
SecretRef = Annotated[str, StringConstraints(pattern=r"^credential-ref:[a-z0-9-]{1,63}$")]
SecretName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
ConnectorKey = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")]


class DataConfigError(ValueError):
    """The operator config or a secret file is missing, unsafe or invalid (fixed text)."""


class ConnectorOperatorConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    secrets: dict[SecretName, SecretRef] = Field(default_factory=dict)
    # Operator-only settings for ``from_operator`` (a local root, a User-Agent contact).
    settings: dict[str, Any] = Field(default_factory=dict)
    max_runs_per_day: Annotated[int, Field(ge=0, le=1000)] | None = None
    max_window_days: Annotated[int, Field(ge=1, le=36600)] | None = None


class StorageOperatorConfig(BaseModel):
    """Which storage provider holds the data root's files, its settings and secret refs."""

    model_config = ConfigDict(extra="forbid", strict=True)

    provider: ConnectorKey
    settings: dict[str, Any] = Field(default_factory=dict)
    secrets: dict[SecretName, SecretRef] = Field(default_factory=dict)

    @field_validator("settings")
    @classmethod
    def _no_inline_secrets(cls, value: dict[str, Any]) -> dict[str, Any]:
        from .connector_kit import secret_like

        def walk(item: Any) -> None:
            if isinstance(item, dict):
                for name, inner in item.items():
                    if secret_like(str(name)):
                        raise ValueError("storage settings must not hold a secret; use secrets")
                    walk(inner)
            elif isinstance(item, list):
                for inner in item:
                    walk(inner)
            elif isinstance(item, str) and item.startswith("credential-ref:"):
                raise ValueError("secret refs belong in storage.secrets")

        walk(value)
        return value


class ResearchDataConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    data_root: Annotated[str, StringConstraints(min_length=1, max_length=4096)]
    daily_cost_cents_max: Annotated[int, Field(ge=0, le=100_000)] = 0
    connectors: dict[ConnectorKey, ConnectorOperatorConfig] = Field(default_factory=dict)
    storage: StorageOperatorConfig | None = None


def _private(path: Path, *, directory: bool) -> None:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        raise DataConfigError(f"{path.name} must not be a symlink")
    if directory != stat.S_ISDIR(info.st_mode):
        raise DataConfigError(f"{path.name} has the wrong file type")
    if info.st_mode & 0o077:
        raise DataConfigError(f"{path.name} must not be readable by group or others")


def load_data_config(state_dir: Path) -> ResearchDataConfig | None:
    """The validated config, or None when the operator has not configured data."""
    path = Path(state_dir) / CONFIG_FILE
    if not path.exists():
        return None
    _private(path, directory=False)
    try:
        config = ResearchDataConfig.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except (ValueError, ValidationError):
        raise DataConfigError("research-data.json is not a valid data config") from None
    if not Path(config.data_root).is_absolute():
        raise DataConfigError("data_root must be an absolute path")
    return config


def _secret_file(state_dir: Path, ref: str) -> Path:
    """The ref's file, checked but not read. Errors name it relative to the state directory."""
    name = ref.split(":", 1)[1]
    shown = f"{SECRETS_DIR}/{name}"
    directory = Path(state_dir) / SECRETS_DIR
    path = directory / name
    try:
        _private(directory, directory=True)
    except FileNotFoundError:
        raise DataConfigError(f"{shown} is missing ({SECRETS_DIR} does not exist)") from None
    except OSError:
        raise DataConfigError(f"{shown} is not readable by this service") from None
    try:
        _private(path, directory=False)
        size = path.lstat().st_size
    except FileNotFoundError:
        raise DataConfigError(f"{shown} is missing") from None
    except OSError:
        raise DataConfigError(f"{shown} is not readable by this service") from None
    except DataConfigError as error:
        raise DataConfigError(f"{SECRETS_DIR}/{error}") from None
    if not os.access(path, os.R_OK):
        raise DataConfigError(f"{shown} is not readable by this service")
    if size == 0:
        raise DataConfigError(f"{shown} is empty or malformed")
    return path


def resolve_secrets(state_dir: Path, refs: dict[str, str], needed: tuple[str, ...]) -> dict:
    """Secret values for ``needed`` names. Refuses a missing ref or an unsafe file."""
    missing = [name for name in needed if name not in refs]
    if missing:
        raise DataConfigError("the operator config names no secret ref for " + ", ".join(missing))
    values = {}
    for name in needed:
        path = _secret_file(state_dir, refs[name])
        shown = f"{SECRETS_DIR}/{path.name}"
        try:
            value = path.read_text(encoding="utf-8").strip()
        except UnicodeDecodeError:
            raise DataConfigError(f"{shown} is empty or malformed") from None
        except OSError:
            raise DataConfigError(f"{shown} is not readable by this service") from None
        if not value or re.search(r"\s", value):
            raise DataConfigError(f"{shown} is empty or malformed")
        values[name] = value
    return values


def connector_secrets_finding(state_dir: Path):
    """The deploy check's view of the connectors' secret files (one ``Finding``): each exists,
    is private and is readable by this user. Never reads a value."""
    from .deploy_check import Finding

    check_id = "config.connector_secrets"
    try:
        config = load_data_config(Path(state_dir))
    except DataConfigError as error:
        return Finding(check_id, "config", "fail", str(error)[:300])
    except OSError:
        return Finding(check_id, "config", "fail", f"{CONFIG_FILE} is not readable.")
    if config is None:
        return Finding(check_id, "config", "skipped", f"{CONFIG_FILE} is not configured.")
    try:
        from .research_data_commands import available_connectors

        needed = {
            cid: tuple(cls.secret_names)
            for cid, cls, _error in available_connectors()
            if cls is not None
        }
    except Exception:  # noqa: BLE001 - a broken plugin must not break the deploy check
        needed = {}
    problems, checked = [], 0
    for connector_id, operator in sorted(config.connectors.items()):
        for name in sorted({*operator.secrets, *needed.get(connector_id, ())}):
            checked += 1
            if name not in operator.secrets:
                problems.append(f"{connector_id}: no secret ref for {name}")
                continue
            try:
                _secret_file(Path(state_dir), operator.secrets[name])
            except DataConfigError as error:
                problems.append(f"{connector_id}: {error}")
    if problems:
        return Finding(
            check_id,
            "config",
            "warn",
            "A connector's secret file is missing or not usable; its ingests will be refused.",
            {"problems": problems[:50]},
        )
    return Finding(
        check_id,
        "config",
        "ok",
        "Every connector secret file is present and private.",
        {"checked": checked},
    )


def write_private(path: Path, text: str) -> None:
    """Test and setup helper: write a file readable only by its owner."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
