"""Shared vocabulary: the replay window, coded refusals, canonical JSON and small checks."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Collection, Mapping
from datetime import date
from typing import Any

REPLAY_START = "2005-01-01"
REPLAY_END = "2022-12-31"
SEALED_START = "2023-01-01"
DATA_LABELS = ("synthetic", "real")
NOTICE = "Replay record: not a gate verdict. It can admit to a season and promotes nothing."
SYNTHETIC_NOTICE = " Synthetic data: it shows the arithmetic and is evidence about no contestant."

_HEX64 = re.compile(r"[0-9a-f]{64}")
# A calendar date anywhere in a string: 2023-01-05T10:00:00Z, 2023/1/5, and 20230105 on its own.
_DATES = (
    re.compile(r"(?<!\d)(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)", re.ASCII),
    re.compile(r"(?<![0-9A-Za-z])(\d{4})(\d{2})(\d{2})(?=T|[^0-9A-Za-z]|$)", re.ASCII),
)


class ReplayRefused(ValueError):  # noqa: N818 - condition name, as in core
    """A coded refusal. ``str()`` is ``code: detail``."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def labelled(body: Mapping[str, Any], data_label: str) -> dict[str, Any]:
    """``body`` with the labels every output of this package carries."""
    synthetic = data_label != "real"
    return {
        **body,
        "data_label": data_label,
        "synthetic": synthetic,
        "is_gate_verdict": False,
        "promotes": "nothing",
        "notice": NOTICE + (SYNTHETIC_NOTICE if synthetic else ""),
    }


def canonical_json(value: Any) -> str:
    try:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        )
    except (TypeError, ValueError, RecursionError) as error:
        raise ReplayRefused("not_canonical_json", str(error)) from None


def frozen_copy(value: Any) -> Any:
    """``value`` as plain JSON types that share nothing with the caller's object."""
    return json.loads(canonical_json(value))


def digest_of(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("ascii")).hexdigest()


def parse_json(text: str) -> Any:
    """JSON without NaN, infinities or repeated keys."""

    def constant(token: str) -> Any:
        raise ReplayRefused("invalid_json", f"{token} is not a number")

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        found = dict(pairs)
        if len(found) != len(pairs):
            raise ReplayRefused("invalid_json", "an object repeats a key")
        return found

    try:
        return json.loads(text, parse_constant=constant, object_pairs_hook=unique)
    except (json.JSONDecodeError, RecursionError) as error:
        raise ReplayRefused("invalid_json", str(error)) from None


def check_digest(value: Any, where: str) -> str:
    if not isinstance(value, str) or not _HEX64.fullmatch(value):
        raise ReplayRefused("invalid_digest", f"{where} must be 64 lowercase hex characters")
    return value


def check_text(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ReplayRefused("invalid_field", f"{where} must be a non-empty string")
    return value


def check_number(
    value: Any,
    where: str,
    *,
    low: float | None = None,
    high: float | None = None,
    above: float | None = None,
    below: float | None = None,
) -> float:
    """A finite real number inside the given bounds (a bool is not one)."""
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ReplayRefused("invalid_number", f"{where} must be a finite number")
    if low is not None and value < low:
        raise ReplayRefused("invalid_number", f"{where} must be at least {low:g}")
    if high is not None and value > high:
        raise ReplayRefused("invalid_number", f"{where} must be at most {high:g}")
    if above is not None and value <= above:
        raise ReplayRefused("invalid_number", f"{where} must be greater than {above:g}")
    if below is not None and value >= below:
        raise ReplayRefused("invalid_number", f"{where} must be less than {below:g}")
    return float(value)


def check_count(value: Any, where: str, *, low: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < low:
        raise ReplayRefused("invalid_number", f"{where} must be a whole number of at least {low}")
    return value


def check_fields(
    value: Any, where: str, required: Collection[str], optional: Collection[str] = ()
) -> dict[str, Any]:
    """Strict: an unknown or missing field is refused."""
    if not isinstance(value, Mapping):
        raise ReplayRefused("invalid_field", f"{where} must be an object")
    unknown = sorted(str(key) for key in value if key not in required and key not in optional)
    missing = sorted(set(required) - set(value))
    if unknown or missing:
        raise ReplayRefused(
            "invalid_field", f"{where}: unknown fields {unknown}, missing fields {missing}"
        )
    return dict(value)


def check_replay_day(value: Any, where: str) -> str:
    """A ``YYYY-MM-DD`` day inside the replay window."""
    try:
        valid = isinstance(value, str) and date.fromisoformat(value).isoformat() == value
    except ValueError:
        valid = False
    if not valid:
        raise ReplayRefused("invalid_date", f"{where} must be a real date written YYYY-MM-DD")
    if value >= SEALED_START:
        raise ReplayRefused(
            "sealed_window_refused", f"{where} is {value}; {SEALED_START} onward is sealed"
        )
    if value < REPLAY_START:
        raise ReplayRefused(
            "before_replay_window", f"{where} is {value}; the replay starts on {REPLAY_START}"
        )
    return value


def _sealed(text: str) -> bool:
    if _HEX64.fullmatch(text):  # a digest is not a date
        return False
    for year, month, day in (found for pattern in _DATES for found in pattern.findall(text)):
        try:
            named = date(int(year), int(month), int(day)).isoformat()
        except ValueError:
            continue
        if named >= SEALED_START:
            return True
    return False


def refuse_sealed_dates(value: Any, where: str) -> None:
    """Refuse a sealed date written anywhere inside a free-form value, keys included.

    Only the sealed side is checked here: a setting may name a history that starts before 2005.
    A bare year or an integer is not read as a date.
    """
    if isinstance(value, str):
        if _sealed(value):
            raise ReplayRefused(
                "sealed_window_refused", f"{where} names a date on or after {SEALED_START}"
            )
    elif isinstance(value, Mapping):
        for key, item in value.items():
            refuse_sealed_dates(key, where)
            refuse_sealed_dates(item, where)
    elif isinstance(value, list | tuple):
        for item in value:
            refuse_sealed_dates(item, where)
