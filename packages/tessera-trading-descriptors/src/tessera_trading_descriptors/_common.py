"""The refusal, the marker for a missing value, and small readers shared by the modules."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import date
from typing import Any

from tessera_trading_panel import PanelRefused, PitRow


class DescriptorRefused(PanelRefused):
    """An input or parameter this package will not work with. ``code`` names the reason. It is a
    ``PanelRefused``, so one ``except`` also covers what the panel's own as-of rules refuse."""


class Missing(Exception):  # noqa: N818 - condition name
    """One descriptor of one name has no value. ``reason`` is the code that is reported."""

    def __init__(self, reason: str, detail: str) -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}")


def reader(item: Any) -> Any:
    """``read(name, default)`` over a mapping or an object; a row view is read through its row."""
    item = getattr(item, "row", item)

    def read(name: str, default: Any = None) -> Any:
        if isinstance(item, Mapping):
            value = item.get(name)
        else:
            value = getattr(item, name, None)
        return default if value is None else value

    return read


def attributes_of(read: Any) -> dict[str, Any]:
    """A dated row's attributes, stored as a mapping or as name and value pairs."""
    return dict(read("attributes", ()))


def day_of(moment: str) -> date:
    return date.fromisoformat(moment[:10])


def number(row: PitRow, reason: str) -> float:
    """The row's value as a finite number, or ``Missing(reason)``."""
    value = row.value
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise Missing(reason, f"{row.field} dated {row.event_time[:10]} is not a finite number")
    return float(value)
