"""Why a held bookkeeping step was refused: a closed code and a bounded, redacted message.

ADR 0237/0253 hold a verified run's refused bookkeeping step instead of failing it, but the
intent keeps only ``held:<tries>:<class>`` (for example ``held:5:Conflict``), so an operator
could not tell a stale revision from "Output has no eligible active retained placement."
(ADR 0262). Every held refusal now carries:

* ``refusal_code``: a closed lowercase token (:data:`CODES`), from the store's own refusal
  text when it is one this module knows, else from the refusal class;
* ``refusal_message``: the store's refusal sentence, printable ASCII, at most
  :data:`MAX_MESSAGE_CHARS`, with secret-, identity-, host- and path-shaped spans redacted
  (``salad_container_log.redact_text``). A message that looks like SQL, a traceback or a
  database error is never kept: the code's fixed sentence stands in for it.

Both go on the ``campaign.bookkeeping_held`` / ``campaign.bookkeeping_needs_operator`` events
and the runner's log line. No schema change: the intent's marker is unchanged.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from .salad_container_log import redact_text

MAX_MESSAGE_CHARS = 200
# Store refusal text (a fixed sentence the store raises) -> closed code. Order matters: the
# first fragment found wins.
KNOWN: tuple[tuple[str, str], ...] = (
    ("revision is no longer current", "stale_revision"),
    ("no eligible active retained placement", "no_eligible_retained_placement"),
    ("custody integrity check failed", "custody_integrity_failed"),
    ("not linked to this attempt", "output_not_linked"),
    ("no unambiguous finite numeric value", "value_missing"),
    ("database is locked", "store_busy"),
    ("database is busy", "store_busy"),
)
# The fallback code of each holdable refusal class (ADR 0237: Conflict, Forbidden, StoreError).
BY_CLASS = {"Conflict": "conflict", "Forbidden": "forbidden", "StoreError": "store_error"}
CODES = frozenset({code for _, code in KNOWN} | set(BY_CLASS.values()) | {"refused"})
# Fixed sentences used when the store's own text is withheld or empty.
FIXED = {
    "stale_revision": "The record's revision moved; the step is rebuilt from fresh state.",
    "store_busy": "The control database was busy.",
    "conflict": "The store refused the step (conflict).",
    "forbidden": "The store refused the step (not permitted).",
    "store_error": "The store refused the step.",
    "refused": "The store refused the step.",
}
# Text that may carry internal detail (SQL, a traceback, a database error): never kept.
_INTERNAL = re.compile(
    r"(?i)\b(?:select|insert|update|delete|pragma|create\s+table|alter\s+table)\b\s"
    r"|sqlite|constraint failed|no such (?:table|column)|traceback|file \"|\.py\b|0x[0-9a-f]{6,}"
)
_TOKEN = re.compile(r"[a-z][a-z0-9_]{0,63}")
# Whether a failed attempt is retried in place (same campaign, same approval), as a closed code
# and its fixed sentence (``campaign_infra_retry.in_place_verdict``).
IN_PLACE_RETRY = "in_place_infra_retry"
INFRA_RETRIES_EXHAUSTED = "infra_retries_exhausted"
NOT_INFRASTRUCTURE = "not_infrastructure"
HOLDOUT_RELEASED = "holdout_released"
RETRY_REASONS = {
    IN_PLACE_RETRY: "The platform retries the stage in this campaign, under its original approval.",
    INFRA_RETRIES_EXHAUSTED: "The stage's approved infrastructure retries are used up.",
    NOT_INFRASTRUCTURE: "The failure is not an infrastructure failure; it gets no infrastructure "
    "retry.",
    HOLDOUT_RELEASED: "The stage's sealed holdout was released; it is never retried in place.",
}


def retry_reason(code: str) -> dict[str, str]:
    """``{"retry_code", "retry_message"}`` of one in-place retry verdict (a closed code)."""
    return {"retry_code": code, "retry_message": RETRY_REASONS[code]}


def refusal_code(error: BaseException | None, message: str | None = None) -> str:
    """The closed code of a refusal (from its known text, else its class)."""
    text = (message if message is not None else str(error or "")).lower()
    for fragment, code in KNOWN:
        if fragment in text:
            return code
    return BY_CLASS.get(type(error).__name__, "refused") if error is not None else "refused"


def refusal_message(error: BaseException | None, code: str | None = None) -> str:
    """The refusal's sentence, bounded, printable and redacted; a fixed sentence when the
    store's text is empty or looks internal."""
    code = code if code in CODES else refusal_code(error)
    return redacted_message(str(error or ""), code)


def redacted_message(raw: str, code: str = "refused") -> str:
    """``raw`` as a bounded, printable, redacted sentence (see ``refusal_message``)."""
    raw = raw[:2000]
    text = "".join(c if " " <= c <= "~" else " " for c in raw)
    text = " ".join(text.split())
    if not text or _INTERNAL.search(text):
        return FIXED.get(code, FIXED["refused"])
    text = redact_text(text)
    if len(text) > MAX_MESSAGE_CHARS:
        text = text[: MAX_MESSAGE_CHARS - 3].rstrip() + "..."
    return text


def held_reason(error: BaseException | None) -> dict[str, str]:
    """``{"refusal_code", "refusal_message"}`` of one held refusal."""
    code = refusal_code(error)
    return {"refusal_code": code, "refusal_message": refusal_message(error, code)}


def closed_reason(code: Any, message: Any) -> dict[str, str] | None:
    """The pair if it is a closed code and a bounded printable message, else None."""
    if type(code) is not str or code not in CODES or not _TOKEN.fullmatch(code):
        return None
    if type(message) is not str or not 0 < len(message) <= MAX_MESSAGE_CHARS:
        return None
    if not all(" " <= c <= "~" for c in message):
        return None
    return {"refusal_code": code, "refusal_message": message}


def latest_held_reasons(
    connection: sqlite3.Connection, project_id: str, campaign_id: str
) -> dict[tuple[str, int, str], dict[str, str]]:
    """The latest recorded reason per (stage_key, attempt, step) of a campaign's held steps.

    A pure read of the held events (newest wins), for status readers that list held intents
    (``campaign_bookkeeping_hold.held_intents``) and want to name why each one is held."""
    from .campaign_bookkeeping_hold import HELD_EVENT, NEEDS_OPERATOR_EVENT

    rows = connection.execute(
        """SELECT json_extract(payload_json,'$.stage_key'), json_extract(payload_json,'$.attempt'),
        json_extract(payload_json,'$.step'), json_extract(payload_json,'$.refusal_code'),
        json_extract(payload_json,'$.refusal_message')
        FROM events WHERE project_id=? AND event_type IN (?,?)
        AND json_extract(payload_json,'$.campaign_id')=?
        AND json_extract(payload_json,'$.refusal_code') IS NOT NULL
        ORDER BY rowid""",
        (project_id, HELD_EVENT, NEEDS_OPERATOR_EVENT, campaign_id),
    ).fetchall()
    found: dict[tuple[str, int, str], dict[str, str]] = {}
    for stage_key, attempt, step, code, message in rows:
        reason = closed_reason(code, message)
        if reason is not None and type(stage_key) is str and type(attempt) is int:
            found[(stage_key, attempt, str(step))] = reason
    return found
