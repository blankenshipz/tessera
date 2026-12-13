"""Open operator holds of a campaign's Salad stages (read-only; ADR 0304 addendum).

Two holds keep a stage waiting, never failed, until an operator acts: a stale or unreadable
operator config (``campaign.stage_waiting_operator_config_stale``, cleared by
``campaign.stage_operator_config_hold_cleared``) and a profile that pins another credential
version than the enrolled one (``campaign.stage_waiting_credential_version_mismatch``, cleared by
``campaign.stage_credential_hold_cleared``). A hold is open while its stage is not terminal and
its newest hold event has no later clearing event. Each open hold reports since when it stands,
the operator config files it names (paths as recorded) or the credential version labels (never a
secret). Nothing here writes or acts.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from .store import _parse_utc

OPERATOR_CONFIG_HELD_EVENT = "campaign.stage_waiting_operator_config_stale"
OPERATOR_CONFIG_HOLD_CLEARED_EVENT = "campaign.stage_operator_config_hold_cleared"
CREDENTIAL_HELD_EVENT = "campaign.stage_waiting_credential_version_mismatch"
CREDENTIAL_HOLD_CLEARED_EVENT = "campaign.stage_credential_hold_cleared"
OPERATOR_CONFIG = "operator_config_stale"
CREDENTIAL_VERSION = "credential_version_mismatch"
# A hold standing longer than this is reported as a stuck finding (report only).
STUCK_AFTER_SECONDS = 30 * 60
_KINDS = (
    (OPERATOR_CONFIG, OPERATOR_CONFIG_HELD_EVENT, OPERATOR_CONFIG_HOLD_CLEARED_EVENT),
    (CREDENTIAL_VERSION, CREDENTIAL_HELD_EVENT, CREDENTIAL_HOLD_CLEARED_EVENT),
)
_TERMINAL_STAGE = (
    "succeeded",
    "failed",
    "refused_budget",
    "blocked_unknown",
    "cancelled",
    "skipped",
)
_MAX_FILES = 8
_MAX_TEXT = 512


def _label(value: Any) -> Any:
    """A version label: an int or short text, nothing else."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return str(value)[:64] if isinstance(value, str) and value else None


def open_holds(
    connection: sqlite3.Connection, campaign: Mapping[str, Any], now: datetime
) -> list[dict[str, Any]]:
    """Each open hold of the campaign, oldest stage first: stage key, kind, since, age."""
    live = {
        r["stage_key"]
        for r in connection.execute(
            f"""SELECT stage_key FROM campaign_stages WHERE campaign_id=?
            AND status NOT IN ({",".join("?" * len(_TERMINAL_STAGE))})""",
            (campaign["id"], *_TERMINAL_STAGE),
        )
    }
    if not live:
        return []
    out: list[dict[str, Any]] = []
    for kind, held_type, cleared_type in _KINDS:
        latest: dict[str, sqlite3.Row] = {}
        cleared: dict[str, int] = {}
        for row in connection.execute(
            """SELECT event_type, cursor, created_at, payload_json,
            json_extract(payload_json,'$.stage_key') AS stage_key FROM events
            WHERE project_id=? AND event_type IN (?,?)
            AND json_extract(payload_json,'$.campaign_id')=? ORDER BY cursor""",
            (campaign["project_id"], held_type, cleared_type, campaign["id"]),
        ):
            key = row["stage_key"]
            if key not in live:
                continue
            if row["event_type"] == held_type:
                latest[key] = row
            else:
                cleared[key] = row["cursor"]
        for key, row in latest.items():
            if cleared.get(key, -1) > row["cursor"]:
                continue
            try:
                body = json.loads(row["payload_json"])
            except ValueError:
                body = {}
            try:
                age = max(0, int((now - _parse_utc(row["created_at"])).total_seconds()))
            except ValueError:
                age = None
            hold: dict[str, Any] = {
                "stage_key": key,
                "kind": kind,
                "since": row["created_at"],
                "age_seconds": age,
            }
            if kind == OPERATOR_CONFIG:
                files = body.get("files") if isinstance(body.get("files"), list) else []
                hold["files"] = [str(f)[:_MAX_TEXT] for f in files[:_MAX_FILES]]
            else:
                hold["pinned_version"] = _label(body.get("pinned_version"))
                hold["version"] = _label(body.get("version"))
            out.append(hold)
    return sorted(out, key=lambda h: (h["since"] or "", h["stage_key"], h["kind"]))


__all__ = ["STUCK_AFTER_SECONDS", "open_holds"]
