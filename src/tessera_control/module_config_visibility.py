"""What a reader who is not the instance owner sees of a research module's config.

The Trading config names the locked plan (``experiment_ref``: its id and content digest), which
is owner-only. Everyone else gets an allowlist of it, so a key added later, or a malformed
config, is withheld until it is listed here. The rule lives in core because a config row
outlives its package. Stored rows and internal readers keep the full config.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from .store import StoreError
from .trading_plugins import TRADING_MODULE_ID

# Config keys anyone who can read modules may see, and the only values shown for each.
_TRADING_PUBLIC: dict[str, tuple[str, ...]] = {"mode": ("data_only",)}
# Set to true beside ``config`` when something was withheld; absent otherwise.
WITHHELD_KEY = "config_withheld"


def config_is_owner_only(module_id: Any) -> bool:
    return module_id == TRADING_MODULE_ID


def reader_is_owner(research_data: Any, actor: Any) -> bool:
    """``ResearchDataStore.reads_as_owner`` for a config read: False whenever the answer cannot
    be established (no store, an actor that is not live, a failed lookup). It grants no access;
    each store still makes its own checks."""
    if research_data is None:
        return False
    try:
        return research_data.reads_as_owner(actor) is True
    except (StoreError, sqlite3.Error):
        return False


def _shown(config: Any) -> dict[str, Any]:
    """The part of a Trading config anyone may see."""
    if not isinstance(config, dict):
        return {}
    return {
        key: config[key]
        for key, values in _TRADING_PUBLIC.items()
        if isinstance(config.get(key), str) and config[key] in values
    }


def visible_record(record: dict[str, Any], *, owner: bool) -> dict[str, Any]:
    """A module state or proposal (any record with ``module_id`` and ``config``) as this reader
    may see it. Returns a new dict when it withholds something; never changes ``record``."""
    if owner is True or not config_is_owner_only(record.get("module_id")):
        return record
    if "config" not in record:
        return record
    config = record["config"]
    shown = _shown(config)
    if shown == config:
        return record
    return {**record, "config": shown, WITHHELD_KEY: True}


def visible_module(entry: dict[str, Any], *, owner: bool) -> dict[str, Any]:
    """A module listing entry, with its state and any pending proposals filtered."""
    entry = dict(entry)
    if entry.get("state") is not None:
        entry["state"] = visible_record(entry["state"], owner=owner)
    if "pending_proposals" in entry:
        entry["pending_proposals"] = [
            visible_record(row, owner=owner) for row in entry["pending_proposals"]
        ]
    return entry


def visible_project_module(record: dict[str, Any], *, owner: bool) -> dict[str, Any]:
    """A project's module record, whose config is the stored text ``config_json`` (null: none).
    Text that cannot be decoded is withheld."""
    if owner is True or not config_is_owner_only(record.get("module_id")):
        return record
    if record.get("config_json") is None:
        return record
    try:
        config = json.loads(record["config_json"])
    except (TypeError, ValueError, RecursionError):
        config = None
    shown = _shown(config)
    if shown == config:
        return record
    text = json.dumps(shown, sort_keys=True, separators=(",", ":"))
    return {**record, "config_json": text, WITHHELD_KEY: True}


__all__ = [
    "WITHHELD_KEY",
    "config_is_owner_only",
    "reader_is_owner",
    "visible_module",
    "visible_project_module",
    "visible_record",
]
