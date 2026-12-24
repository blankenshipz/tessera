"""Canonical records: one JSON form, one digest, one label, and never a gate verdict.

A record's bytes are JSON with sorted keys, compact separators and ASCII only. Floats use Python's
shortest round-trip form, ``-0.0`` is written ``0.0``, and NaN and infinities are refused, so equal
results always give equal bytes. ``record_digest`` is the SHA-256 of those bytes without the
digest itself. It shows that a record was changed, not who made it.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from typing import Any

from ._common import StressRefused, text

RECORD_FORMAT = "tessera-trading-stress-record-v1"
SYNTHETIC = "synthetic"
RESAMPLED = "resampled"
LABELS = (SYNTHETIC, RESAMPLED)

_RECORD_FIELDS = {"format", "kind", "label", "gate_verdict", "payload", "record_digest"}


def plain(value: Any) -> Any:
    """JSON types only. Tuples become lists and ``-0.0`` becomes ``0.0``."""
    if isinstance(value, Mapping):
        if not all(isinstance(key, str) for key in value):
            raise StressRefused("not_canonical", "object keys must be strings")
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    if isinstance(value, float):
        if not math.isfinite(value):
            raise StressRefused("not_canonical", "a number is not finite")
        return value + 0.0
    if value is None or isinstance(value, (str, int)):
        return value
    raise StressRefused("not_canonical", f"not serializable: {type(value).__name__}")


def canonical_bytes(value: Any) -> bytes:
    return json.dumps(plain(value), sort_keys=True, separators=(",", ":"), allow_nan=False).encode(
        "ascii"
    )


def digest(value: Any) -> str:
    """SHA-256 of the canonical JSON."""
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def parse_json(source: str) -> Any:
    """Strict JSON: no NaN or infinities, and no object that repeats a key."""

    def refuse(token: str) -> Any:
        raise StressRefused("json_invalid", f"{token} is not a number")

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        found = dict(pairs)
        if len(found) != len(pairs):
            raise StressRefused("json_invalid", "a JSON object repeats a key")
        return found

    try:
        return json.loads(source, parse_constant=refuse, object_pairs_hook=unique)
    except json.JSONDecodeError as error:
        raise StressRefused("json_invalid", str(error)) from None


def check_label(value: Any) -> str:
    if value not in LABELS:
        raise StressRefused("label_invalid", f"label must be one of {list(LABELS)}")
    return value


def _refuse_verdicts(value: Any) -> None:
    if isinstance(value, Mapping):
        if value.get("gate_verdict", False) is not False:
            raise StressRefused("gate_verdict_refused", "a stress record is never a gate verdict")
        for item in value.values():
            _refuse_verdicts(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _refuse_verdicts(item)


def make_record(kind: str, label: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """The labelled record of ``payload``, with its digest."""
    _refuse_verdicts(payload)
    body = {
        "format": RECORD_FORMAT,
        "kind": text(kind, "kind"),
        "label": check_label(label),
        "gate_verdict": False,
        "payload": plain(payload),
    }
    return {**body, "record_digest": digest(body)}


def verify_record(record: Any) -> str:
    """The digest of an intact record. Anything else is refused."""
    if not isinstance(record, Mapping) or set(record) != _RECORD_FIELDS:
        raise StressRefused("record_invalid", f"a record has the fields {sorted(_RECORD_FIELDS)}")
    if record["format"] != RECORD_FORMAT:
        raise StressRefused("record_invalid", f"format must be {RECORD_FORMAT}")
    check_label(record["label"])
    _refuse_verdicts(record)
    body = {key: value for key, value in record.items() if key != "record_digest"}
    found = digest(body)
    if found != record["record_digest"]:
        raise StressRefused("record_digest_mismatch", "the record was changed after it was made")
    return found
