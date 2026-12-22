"""Split and dividend arithmetic for HistoricalData.net daily rows: pure functions, no I/O.

``split`` is ``from:to``: ``1:3`` is a 3-for-1 split, so one old share becomes ``to / from``
new ones. Terms joined by ``+`` multiply and decimals are allowed.

Three numbers for one day, on purpose different when a dividend is paid::

    gross_return = (close * share_multiplier + dividend) / prev_close
    event_factor = share_multiplier * prev_close / (prev_close - dividend)      # and * d / n
    audit_factor = event_factor * close / prev_close

* ``gross_return`` is what a holder's one unit became; ``total_return`` is it minus one. This is
  the return to use for labels.
* ``event_factor`` is what the vendor's adjustment alone does to the raw price ratio
  (``ADJ:SPIN:n:d`` scales the earlier price by ``n / d``, hence ``d / n``). It is 1 on a day
  with no event.
* ``audit_factor`` is the ratio of consecutive ``adj_close`` values the vendor's method implies.

MSFT 2004-11-15 (29.97 to 27.39, dividends of 3.08): ``gross_return`` 1.01668, ``event_factor``
1.11454, ``audit_factor`` 1.01859. The last two are for auditing only, never a return.

A spin-off's distributed shares are not in the vendor's row, so ``gross_return`` on an
``ADJ:SPIN`` day omits their value; ``event_factor`` is the only place the ratio is used.
"""

from __future__ import annotations

import math

from tessera_control.connector_kit import ConnectorError

from .hdnet import _CURRENCY, _SPIN, _SPLIT, dividend_type_has_cash


class ReturnRefused(ValueError):  # noqa: N818 - condition name
    """A return that cannot be computed honestly. ``code`` names the reason."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        super().__init__(f"{code}: {detail}")


def split_multiplier(split: str | None) -> float:
    """New shares per old share: ``to / from``, multiplied over ``+``-joined terms. No split
    (``None`` or blank) is 1. A malformed, zero or negative ratio is refused."""
    if split is None or split == "":
        return 1.0
    if not isinstance(split, str) or not _SPLIT.fullmatch(split):
        raise ReturnRefused("split_malformed", f"{split!r} is not from:to")
    multiplier = 1.0
    for term in split.split("+"):
        old, new = (float(part) for part in term.split(":"))
        if old <= 0 or new <= 0:
            raise ReturnRefused("split_malformed", f"{split!r} has a ratio that is not positive")
        multiplier *= new / old
    if not math.isfinite(multiplier) or multiplier <= 0:
        raise ReturnRefused("split_malformed", f"{split!r} is out of range")
    return multiplier


def spin_multiplier(dividend_type: str | None) -> float:
    """``d / n`` over the ``ADJ:SPIN:n:d`` tokens of a ``dividend_type``; 1 without one."""
    multiplier = 1.0
    for token in (dividend_type or "").split("+"):
        spin = _SPIN.fullmatch(token)
        if spin is not None:
            multiplier *= int(spin.group(2)) / int(spin.group(1))
    return multiplier


def has_spin(dividend_type: str | None) -> bool:
    return any(_SPIN.fullmatch(token) for token in (dividend_type or "").split("+"))


def _price(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ReturnRefused("price_invalid", f"{name} is not a number")
    if not math.isfinite(value) or value <= 0:
        raise ReturnRefused("price_invalid", f"{name} must be positive and finite")
    return float(value)


def _cash(prev_close: float, dividend: float | None, dividend_type: str | None) -> float:
    """The day's cash amount in the price's currency, or a refusal."""
    try:
        cash_type = dividend_type_has_cash(dividend_type or "")
    except ConnectorError as error:
        raise ReturnRefused("dividend_type_malformed", str(error)) from None
    for token in (dividend_type or "").split("+"):
        if token == "ADJ:UNKNOWN":
            raise ReturnRefused("adjustment_unknown", "the vendor marks the adjustment unknown")
        if _CURRENCY.fullmatch(token):
            raise ReturnRefused("dividend_currency", f"the dividend is in {token[4:]}")
    if dividend is None:
        if cash_type:
            raise ReturnRefused("dividend_missing", "a cash dividend type carries no amount")
        return 0.0
    if isinstance(dividend, bool) or not isinstance(dividend, int | float):
        raise ReturnRefused("dividend_invalid", "the dividend is not a number")
    if not math.isfinite(dividend) or dividend < 0:
        raise ReturnRefused("dividend_invalid", "the dividend must be finite and not negative")
    if dividend >= prev_close:
        raise ReturnRefused("dividend_exceeds_price", "the dividend is at least the prior close")
    return float(dividend)


def gross_return(
    prev_close: float,
    close: float,
    split: str | None = None,
    dividend: float | None = None,
    dividend_type: str | None = None,
) -> float:
    """``(close * share_multiplier + dividend) / prev_close``: one unit held becomes this."""
    before, after = _price(prev_close, "prev_close"), _price(close, "close")
    cash = _cash(before, dividend, dividend_type)
    return (after * split_multiplier(split) + cash) / before


def total_return(
    prev_close: float,
    close: float,
    split: str | None = None,
    dividend: float | None = None,
    dividend_type: str | None = None,
) -> float:
    """The net total return, ``gross_return - 1``."""
    return gross_return(prev_close, close, split, dividend, dividend_type) - 1.0


def event_factor(
    prev_close: float,
    split: str | None = None,
    dividend: float | None = None,
    dividend_type: str | None = None,
) -> float:
    """The vendor-style adjustment the day's events imply (audit only, never a return)."""
    before = _price(prev_close, "prev_close")
    cash = _cash(before, dividend, dividend_type)
    return split_multiplier(split) * spin_multiplier(dividend_type) * before / (before - cash)


def audit_factor(
    prev_close: float,
    close: float,
    split: str | None = None,
    dividend: float | None = None,
    dividend_type: str | None = None,
) -> float:
    """``event_factor * close / prev_close``: the ``adj_close`` ratio the events imply."""
    factor = event_factor(prev_close, split, dividend, dividend_type)
    return factor * _price(close, "close") / _price(prev_close, "prev_close")
