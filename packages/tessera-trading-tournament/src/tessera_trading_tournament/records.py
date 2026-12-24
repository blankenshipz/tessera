"""Shared vocabulary: the evidence label, coded refusals, canonical JSON and small checks."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from fractions import Fraction
from typing import Any

EVIDENCE_CLASS = "live_paper_descriptive"
NOTICE = "Descriptive paper record: it decides nothing."
PROVENANCES = ("toy", "replay")


class TournamentRefused(ValueError):  # noqa: N818 - condition name, as in core
    """A coded refusal. ``str()`` is ``code: detail``."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def labelled(body: Mapping[str, Any]) -> dict[str, Any]:
    """``body`` with the evidence label every output of this package carries."""
    return {**body, "evidence_class": EVIDENCE_CLASS, "notice": NOTICE}


def omit_unset(body: Mapping[str, Any], *optional: str) -> dict[str, Any]:
    """``body`` without those of the ``optional`` fields that are ``None``."""
    return {k: v for k, v in body.items() if k not in optional or v is not None}


def canonical_json(value: Any) -> str:
    try:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        )
    except (TypeError, ValueError) as error:
        raise TournamentRefused("not_canonical_json", str(error)) from None


def sha256_hex(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def digest_of(value: Any) -> str:
    return sha256_hex(canonical_json(value).encode("ascii"))


def check_digest(value: Any, where: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(ch not in "0123456789abcdef" for ch in value)
    ):
        raise TournamentRefused("invalid_digest", f"{where} must be 64 lowercase hex characters")
    return value


def check_text(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TournamentRefused("invalid_field", f"{where} must be a non-empty string")
    return value


def check_number(value: Any, where: str, *, positive: bool = False) -> float:
    """A finite real number (a bool is not one)."""
    try:
        finite = not isinstance(value, bool) and isinstance(value, int | float)
        finite = finite and math.isfinite(value)
    except OverflowError:  # an integer too large for a float
        finite = False
    if not finite:
        raise TournamentRefused("invalid_number", f"{where} must be a finite number")
    if positive and value <= 0:
        raise TournamentRefused("invalid_number", f"{where} must be greater than 0")
    return float(value)


def check_names(names: Sequence[str], where: str) -> tuple[str, ...]:
    """Unique non-empty names, sorted."""
    if isinstance(names, str | bytes):
        raise TournamentRefused("invalid_field", f"{where} must be a list of names")
    found = tuple(sorted(check_text(name, where) for name in names))
    if not found or len(set(found)) != len(found):
        raise TournamentRefused("invalid_field", f"{where} must be non-empty and unique")
    return found


def check_day(value: Any, where: str = "trading_date") -> str:
    try:
        if isinstance(value, str) and date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    raise TournamentRefused("invalid_date", f"{where} must be a real date written YYYY-MM-DD")


def utc_text(instant: datetime) -> str:
    """Fixed-width UTC text, so later instants sort later."""
    if not isinstance(instant, datetime) or instant.utcoffset() is None:
        raise TournamentRefused("invalid_time", "a time must carry a UTC offset")
    return instant.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def check_time(value: Any, where: str) -> str:
    """An ISO 8601 time with an offset, as fixed-width UTC text."""
    if isinstance(value, str):
        try:
            return utc_text(datetime.fromisoformat(value))
        except ValueError:
            pass
    raise TournamentRefused("invalid_time", f"{where} must be an ISO 8601 time with an offset")


def share(value: Any, where: str) -> Fraction:
    """A fraction in (0, 1] read exactly as written, so 0.95 of 20 names is 19 names."""
    exact = Fraction(str(check_number(value, where)))
    if not 0 < exact <= 1:
        raise TournamentRefused("invalid_number", f"{where} must be in (0, 1]")
    return exact
