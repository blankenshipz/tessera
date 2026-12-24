"""The refusal type and the peers' own number, time and digest rules, imported here only."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from tessera_trading_panel._common import (
    canonical_bytes,
    check_day,
    digest,
    finite,
    parse_utc,
    utc_text,
)

SYNTHETIC = "synthetic"

__all__ = [
    "SYNTHETIC",
    "MarketModelRefused",
    "canonical_bytes",
    "check_day",
    "digest",
    "finite",
    "parse_utc",
    "peer_refusals",
    "sha256_text",
    "utc_text",
    "whole",
]


class MarketModelRefused(ValueError):  # noqa: N818 - condition name, as in the peer packages
    """Something this package will not do. ``reason`` is a stable code; ``str()`` is
    ``reason: detail``."""

    def __init__(self, reason: str, detail: str) -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}")

    @property
    def code(self) -> str:
        """``reason``, under the name the peer packages use."""
        return self.reason


@contextmanager
def peer_refusals() -> Iterator[None]:
    """A coded refusal of a peer package as this package's own, with the same code."""
    try:
        yield
    except MarketModelRefused:
        raise
    except ValueError as error:
        code = getattr(error, "code", None)
        if code is None:
            raise
        raise MarketModelRefused(code, getattr(error, "detail", str(error))) from error


def whole(value: Any, name: str, least: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < least:
        raise MarketModelRefused("parameter_invalid", f"{name} must be an integer >= {least}")
    return value


def sha256_text(value: Any, name: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(letter not in "0123456789abcdef" for letter in value)
    ):
        raise MarketModelRefused("digest_invalid", f"{name} must be 64 lowercase hex digits")
    return value
