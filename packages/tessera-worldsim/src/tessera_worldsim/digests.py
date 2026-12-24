"""Canonical JSON and SHA-256 digests.

For the JSON values core accepts, ``canonical_digest`` equals
``tessera_control.store.canonical_digest``. It is stricter in one way: NaN and infinity have no
JSON form, so they are refused instead of written as non-standard tokens.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from pydantic import BaseModel


def canonical_json(value: Any) -> bytes:
    """Sorted keys, no spaces, ASCII only. Raises ``ValueError`` for a non-finite number."""
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")


def canonical_digest(value: Any) -> str:
    """Hex SHA-256 of the canonical JSON of a model or a JSON value."""
    return hashlib.sha256(canonical_json(value)).hexdigest()
