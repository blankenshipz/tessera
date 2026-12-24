"""The refusal type and small checks shared by the market-state modules."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

# The panel's own time, number and digest rules, so that both packages read a row alike. They are
# imported here only.
from tessera_trading_panel._common import digest, finite, parse_utc, utc_text

__all__ = [
    "MarketStateRefused",
    "digest",
    "finite",
    "parse_utc",
    "peer_refusals",
    "utc_text",
    "whole",
]


class MarketStateRefused(ValueError):  # noqa: N818 - condition name, as in the peer packages
    """Something this package will not compute. ``str()`` is ``code: detail``."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


@contextmanager
def peer_refusals() -> Iterator[None]:
    """A coded refusal of a peer package as this package's own, with the same code. Arithmetic
    that leaves the range of a float is refused as ``value_invalid``."""
    try:
        yield
    except MarketStateRefused:
        raise
    except OverflowError as error:
        raise MarketStateRefused("value_invalid", f"a number is too large: {error}") from None
    except ValueError as error:
        code = getattr(error, "code", None)
        if code is None and "in fsum" in str(error):
            # math.fsum's error for infinities of both signs, which finite inputs can overflow to
            raise MarketStateRefused("value_invalid", "a number is too large") from None
        if code is None:
            raise
        detail = getattr(error, "detail", str(error))
        raise MarketStateRefused(code, detail) from None


def whole(value: Any, name: str, least: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < least:
        raise MarketStateRefused("parameter_invalid", f"{name} must be an integer >= {least}")
    return value
