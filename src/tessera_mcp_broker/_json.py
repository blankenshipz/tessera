"""Bounded, strict JSON helpers.

``canonical_json`` gives the same bytes as the platform's ``canonical_json_bytes`` (a test
compares them). It is written here because importing any ``tessera_control`` module also loads
the control API and its store, which this package must not need at import time.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any


def canonical_json(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def sha256_json(value: Any) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def strict_loads(data: bytes | str) -> Any:
    """Parse JSON, raising ``ValueError`` for NaN, bad UTF-8, lone surrogates or deep nesting."""
    try:
        value = json.loads(data, parse_constant=_refuse_constant)
        canonical_json(value)  # refuses 1e999 and text that cannot be encoded again
    except RecursionError:
        raise ValueError("JSON is nested too deeply") from None
    return value
