"""Control's own read of the guardian's per-frame record (ADR 0041 sections 2 and 7).

A billable frame settles on a guardian verdict that *control* read over the authenticated
status channel, not on what the executor reported. ``GuardianRecordReader.read`` returns the
guardian's ``frame_record`` for one reservation after a closed-shape check, or ``None`` when the
guardian cannot be reached or answers anything else. It never raises, so the settlement path
treats every failure the same way: no verdict, the hold stays.

The HTTPS reader uses the same pinned, authenticated admin channel as the executor's guardian
status read. Its closed config file is an owner-only (0600) JSON document naming the endpoint and
the files that hold the token and CA; no secret value lives in it.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Protocol

log = logging.getLogger(__name__)

VERDICTS = frozenset({"open", "stopped", "reconciled", "absent"})
FINAL_STATUSES = frozenset({"reserved", "armed", "stopped", "reconciled", "unknown"})
FRAME_RECORD_KEYS = frozenset({"reservation", "verdict", "sequence", "record_digest"})
CONFIG_SCHEMA = "tessera.salad.guardian-read.v1"
_CONFIG_KEYS = frozenset({"schema", "host", "port", "token_file", "ca_file", "certificate_sha256"})
_HEX = frozenset("0123456789abcdef")
DELETE_REPLY_KEYS = frozenset(
    {"reservation", "deleted", "already_deleted", "provider_id", "event_sequence", "event_digest"}
)
# The guardian's receipt fields that ride along on the reply (ADR 0228). Allowed, each with its
# closed shape; any key outside both sets refuses the reply.
DELETE_RECEIPT_KEYS = frozenset(
    {"group", "response_status", "already_gone", "deleted_at", "read", "accrued_cents"}
)
DELETE_RESPONSE_STATUSES = frozenset({200, 202, 204, 404})


def _log_failure(operation: str, error: Exception) -> None:
    """Debug detail for an answer reported as None: the type name only, never the text."""
    log.debug("guardian %s not read: %s", operation, type(error).__name__)


class GuardianRecordReader(Protocol):
    def read(self, reservation: str) -> dict[str, Any] | None:
        """The validated ``frame_record`` for ``reservation``, or None. Never raises."""


def validate_frame_record(value: object, reservation: str) -> dict[str, Any] | None:
    """The closed ``frame_record`` shape for exactly this reservation, else None."""
    if (
        type(value) is not dict
        or set(value) != FRAME_RECORD_KEYS
        or value["reservation"] != reservation
        or value["verdict"] not in VERDICTS
        or type(value["sequence"]) is not int
        or value["sequence"] < 0
        or type(value["record_digest"]) is not str
        or len(value["record_digest"]) != 64
        or set(value["record_digest"]) - _HEX
    ):
        return None
    return dict(value)


def _hex(value: object, length: int) -> bool:
    return type(value) is str and len(value) == length and not set(value) - _HEX


def _receipt_fields_ok(value: dict[str, Any]) -> bool:
    """The optional receipt fields of a delete reply, each in its closed shape when present."""
    checks = {
        "group": lambda v: type(v) is str and 0 < len(v) <= 200,
        "response_status": lambda v: type(v) is int and v in DELETE_RESPONSE_STATUSES,
        "already_gone": lambda v: type(v) is bool,
        "deleted_at": lambda v: type(v) in {int, float} and v >= 0,
        "read": lambda v: type(v) is dict and v.get("state") in {"stopped", "gone"},
        "accrued_cents": lambda v: type(v) is str and len(v) <= 40,
    }
    return all(checks[key](value[key]) for key in DELETE_RECEIPT_KEYS if key in value)


def validate_delete_reply(value: object, reservation: str) -> dict[str, Any] | None:
    """The closed ``delete_settled_group`` success shape for exactly this reservation, else
    None. Only ``deleted: true`` is a deletion; nothing is inferred from any other answer."""
    if (
        not _hex(reservation, 64)
        or type(value) is not dict
        or not DELETE_REPLY_KEYS <= set(value) <= DELETE_REPLY_KEYS | DELETE_RECEIPT_KEYS
        or not _receipt_fields_ok(value)
        or value["reservation"] != reservation
        or value["deleted"] is not True
        or type(value["already_deleted"]) is not bool
        or not _hex(value["provider_id"], 32)
        or type(value["event_sequence"]) is not int
        or value["event_sequence"] < 0
        or not _hex(value["event_digest"], 64)
    ):
        return None
    return dict(value)


GROUP_STATE_OUTCOMES = frozenset({"exists", "stopped", "absent", "unreadable"})
GROUP_STATE_STATUSES = frozenset(
    {"pending", "running", "stopped", "succeeded", "failed", "deploying"}
)


def validate_group_state_reply(value: object, reservation: str) -> dict[str, Any] | None:
    """The closed ``group_state`` reply for exactly this reservation, else None. ``absent``
    must carry the guardian's proof token and a recorded identity must be a 32-hex group id;
    no free text passes (``detail`` is a closed identifier)."""
    from .salad_group_state import REPLY_KEYS

    if type(value) is not dict or set(value) != REPLY_KEYS:
        return None
    count, status, detail = value["instance_count"], value["provider_status"], value["detail"]
    label, name = value["group_label"], value["group_name"]
    if (
        value["reservation"] != reservation
        or value["outcome"] not in GROUP_STATE_OUTCOMES
        or value["identity_used"] not in {"provider_id", "group_name"}
        or type(value["identity_recorded"]) is not bool
        or value["identity_recorded"] != (value["identity_used"] == "provider_id")
        or not (
            _hex(value["provider_id"], 32)
            if value["identity_recorded"]
            else value["provider_id"] is None
        )
        or type(name) is not str
        or not 0 < len(name) <= 200
        or not (count is None or (type(count) is int and count >= 0))
        or value["instance_counts_complete"] not in (None, True, False)
        or not (status is None or status in GROUP_STATE_STATUSES)
        or type(value["read_at"]) not in {int, float}
        or value["read_at"] < 0
        or type(value["provider_reads"]) is not int
        or not 0 <= value["provider_reads"] <= 3
        or not (detail is None or (type(detail) is str and _token_ok(detail)))
        or not (label is None or _label_ok(label))
        or (value["outcome"] == "absent" and detail != "name_404_list_complete")
        or (value["outcome"] == "stopped" and status != "stopped")
    ):
        return None
    return dict(value)


def _token_ok(value: str) -> bool:
    import re

    return re.fullmatch(r"[a-z][a-z0-9_]{0,63}", value) is not None


class HttpsGuardianRecordReader:
    """Reads ``frame_record`` from the guardian's status reply over a pinned TLS client."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def read(self, reservation: str) -> dict[str, Any] | None:
        try:
            reply = self._client._call({"operation": "status", "reservation": reservation})
        except Exception as error:  # noqa: BLE001 - never raises (see the docstring)
            _log_failure("status", error)
            return None
        if type(reply) is not dict:
            return None
        return validate_frame_record(reply.get("frame_record"), reservation)

    def delete_settled_group(self, reservation: str) -> dict[str, Any] | None:
        """Ask the guardian to delete the settled container group of ``reservation`` over the
        admin channel. The validated success reply, or None on any refusal, error or
        malformed answer (the group is then kept). Never raises; the guardian re-checks its
        own facts before it deletes anything."""
        if not _hex(reservation, 64):
            return None
        try:
            reply = self._client._call(
                {"operation": "delete_settled_group", "reservation": reservation}
            )
        except Exception as error:  # noqa: BLE001 - never raises (see the docstring)
            _log_failure("delete_settled_group", error)
            return None
        return validate_delete_reply(reply, reservation)

    def release(self, reservation: str, kind: str, reason: str) -> dict[str, Any]:
        """Ask the guardian to close this frame over the admin channel: ``kind`` ``unclaimed``
        (control closed the attempt with no create ever claimed) or ``close`` (a settled
        attempt: close now if the provider shows it stopped).

        Never raises. Returns ``{"outcome": "released"|"requested"|"refused"|"unavailable",
        "code": closed refusal code or None}``; the guardian confirms with its own provider
        reads, so ``requested`` means it is fenced and waiting on them."""
        if not _hex(reservation, 64):
            return {"outcome": "unavailable", "code": None}
        if kind == "unclaimed":
            body = {
                "operation": "release_unclaimed",
                "reservation": reservation,
                "proof": {"proof": "no_create_or_start_claim", "reason": reason},
            }
        else:
            body = {"operation": "close_frame", "reservation": reservation}
        try:
            reply = self._client._call(body)
        except Exception as error:  # noqa: BLE001 - only a closed outcome leaves here
            code = getattr(error, "code", None)
            code = code if isinstance(code, str) and len(code) <= 64 else None
            refused = type(error).__name__ == "GuardianRefused"
            return {"outcome": "refused" if refused else "unavailable", "code": code}
        status = reply.get("status") if type(reply) is dict else None
        if status in {"reconciled", "stopped"}:
            return {"outcome": "released", "code": None}
        if status in {"reserved", "armed", "unknown"}:
            return {"outcome": "requested", "code": None}
        return {"outcome": "unavailable", "code": None}

    def read_final(self, reservation: str) -> dict[str, Any] | None:
        """ADR 0212: the guardian's final status for ``reservation``, projected exactly as the
        executor records it (``project_guardian_final``), from the same read-only ``status``
        call; None when the guardian cannot be reached or answers anything unprojectable.
        Never raises."""
        try:
            reply = self._client._call({"operation": "status", "reservation": reservation})
        except Exception as error:  # noqa: BLE001 - never raises (see the docstring)
            _log_failure("final status", error)
            return None
        if type(reply) is not dict or reply.get("status") not in FINAL_STATUSES:
            return None
        from .campaign_salad_executor import project_guardian_final

        try:
            return project_guardian_final(reply)
        except Exception as error:  # noqa: BLE001 - never raises (see the docstring)
            _log_failure("final status projection", error)
            return None

    def holds(self, reservation: str) -> tuple[bool, str | None] | None:
        """Whether this guardian's own custody database holds ``reservation``, and the
        guardian's ``group_label``, from its read-only ``holds`` answer; None on any error,
        refusal or malformed reply (an older guardian refuses the operation). Never raises."""
        if not _hex(reservation, 64):
            return None
        try:
            reply = self._client._call({"operation": "holds", "reservation": reservation})
        except Exception as error:  # noqa: BLE001 - never raises (see the docstring)
            _log_failure("holds", error)
            return None
        if (
            type(reply) is not dict
            or set(reply) != HOLDS_REPLY_KEYS
            or reply["reservation"] != reservation
            or type(reply["held"]) is not bool
            or not (reply["group_label"] is None or _label_ok(reply["group_label"]))
        ):
            return None
        return reply["held"], reply["group_label"]

    def group_state(self, reservation: str) -> dict[str, Any]:
        """The guardian's read-only provider read of ``reservation``'s container group (its
        ``group_state`` admin action, ``salad_group_state``). Never raises. Returns
        ``{"outcome": "answered", "reply": <validated reply>}``, or ``{"outcome": "refused" |
        "unavailable" | "malformed", "code": closed code or None}``."""
        if not _hex(reservation, 64):
            return {"outcome": "unavailable", "code": None}
        try:
            reply = self._client._call({"operation": "group_state", "reservation": reservation})
        except Exception as error:  # noqa: BLE001 - only a closed outcome leaves here
            code = getattr(error, "code", None)
            code = code if isinstance(code, str) and len(code) <= 64 else None
            refused = type(error).__name__ == "GuardianRefused"
            return {"outcome": "refused" if refused else "unavailable", "code": code}
        valid = validate_group_state_reply(reply, reservation)
        if valid is None:
            return {"outcome": "malformed", "code": None}
        return {"outcome": "answered", "reply": valid}


HOLDS_REPLY_KEYS = frozenset({"reservation", "held", "group_label"})
MIN_GUARDIAN_READERS = 2
MAX_GUARDIAN_READERS = 8


def _label_ok(value: object) -> bool:
    from .salad_safety_service import GROUP_LABEL_PATTERN

    return type(value) is str and GROUP_LABEL_PATTERN.fullmatch(value) is not None


class GuardianReaderSet:
    """Control's reads of several guardians on one Salad organization (one reader each).

    Each guardian keeps its own custody database, so a reservation lives in exactly one of
    them. Before every read, ``final`` read or settled-group delete, every guardian is asked
    the read-only ``holds`` question; the call goes to the one guardian that holds the
    reservation, and only when every guardian answered, every answer names a distinct
    ``group_label`` and exactly one holds it. Anything else (a guardian unreachable, an
    unlabelled or duplicated label, nobody or two holding it) answers None: no verdict, the
    hold stays and the group is kept, exactly as when the single reader cannot answer.
    Nothing is cached, so a second holder appearing later is still refused."""

    def __init__(self, readers: list[Any]) -> None:
        if not MIN_GUARDIAN_READERS <= len(readers) <= MAX_GUARDIAN_READERS:
            raise ValueError("a guardian reader set needs 2 to 8 readers")
        self._readers = tuple(readers)

    @property
    def readers(self) -> tuple[Any, ...]:
        return self._readers

    def owner(self, reservation: str) -> Any | None:
        """The one reader whose guardian holds ``reservation``, else None. Never raises."""
        answers = []
        for reader in self._readers:
            try:
                answer = reader.holds(reservation)
            except Exception as error:  # noqa: BLE001 - never raises (see the docstring)
                _log_failure("holds", error)
                return None
            if answer is None:
                return None
            answers.append(answer)
        labels = [label for _, label in answers]
        if any(label is None for label in labels) or len(set(labels)) != len(labels):
            return None
        holders = [reader for reader, (held, _) in zip(self._readers, answers, strict=True) if held]
        return holders[0] if len(holders) == 1 else None

    def read(self, reservation: str) -> dict[str, Any] | None:
        reader = self.owner(reservation)
        return None if reader is None else reader.read(reservation)

    def read_final(self, reservation: str) -> dict[str, Any] | None:
        reader = self.owner(reservation)
        return None if reader is None else reader.read_final(reservation)

    def delete_settled_group(self, reservation: str) -> dict[str, Any] | None:
        reader = self.owner(reservation)
        return None if reader is None else reader.delete_settled_group(reservation)

    def group_state(self, reservation: str) -> dict[str, Any]:
        """Asked only of the one guardian that holds ``reservation`` (ADR 0280)."""
        reader = self.owner(reservation)
        if reader is None:
            return {"outcome": "unavailable", "code": "guardian_owner_unresolved"}
        return reader.group_state(reservation)

    def release(self, reservation: str, kind: str, reason: str) -> dict[str, Any]:
        reader = self.owner(reservation)
        if reader is None:
            return {"outcome": "unavailable", "code": None}
        return reader.release(reservation, kind, reason)


def load_reader_config(path: Path | str) -> dict[str, Any]:
    """The closed, validated reader config; ``ValueError`` (no value echoed) otherwise."""
    from .salad_live_check import _private_bytes

    try:
        document = json.loads(_private_bytes(path, 16384))
    except (OSError, ValueError):
        raise ValueError("the guardian read config is unavailable or not private JSON") from None
    if type(document) is not dict or set(document) != _CONFIG_KEYS:
        raise ValueError("the guardian read config must have exactly its documented keys")
    host, port, digest = document["host"], document["port"], document["certificate_sha256"]
    if (
        document["schema"] != CONFIG_SCHEMA
        or type(host) is not str
        or not host
        or any(c in host for c in "/:@\\\r\n ")
        or type(port) is not int
        or port != 443
        or type(digest) is not str
        or len(digest) != 64
        or set(digest) - _HEX
        or any(
            type(document[name]) is not str or not document[name].startswith("/")
            for name in ("token_file", "ca_file")
        )
    ):
        raise ValueError("the guardian read config has an invalid value")
    return {name: document[name] for name in _CONFIG_KEYS - {"schema"}}


def build_https_reader(path: Path | str) -> HttpsGuardianRecordReader:
    """The reader a config file describes (no connection is made until the first read)."""
    from .salad_server import SaladSafetyHTTPSClient

    fields = load_reader_config(path)
    return HttpsGuardianRecordReader(SaladSafetyHTTPSClient(**fields))


def build_https_reader_set(paths: list[str]) -> GuardianReaderSet:
    """One reader per config file (``salad_guardian_reads``); each file is validated."""
    if (
        type(paths) is not list
        or not MIN_GUARDIAN_READERS <= len(paths) <= MAX_GUARDIAN_READERS
        or any(type(p) is not str or not p.startswith("/") for p in paths)
        or len(set(paths)) != len(paths)
    ):
        raise ValueError("salad_guardian_reads must list 2 to 8 distinct absolute paths")
    fields = [load_reader_config(path) for path in paths]
    if len({(f["host"], f["certificate_sha256"]) for f in fields}) != len(fields):
        raise ValueError("salad_guardian_reads must name distinct guardians")
    from .salad_server import SaladSafetyHTTPSClient

    return GuardianReaderSet(
        [HttpsGuardianRecordReader(SaladSafetyHTTPSClient(**f)) for f in fields]
    )
