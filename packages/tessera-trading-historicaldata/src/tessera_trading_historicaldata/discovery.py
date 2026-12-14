"""Trading-scoped discovery: the ``tessera.trading.connectors`` entry-point group.

These wrappers are deliberately **not** in core's ``tessera.research_connectors`` group, so
a core install (and core's ``available_connectors``) never lists, loads or runs them. Only
Trading-platform code calls :func:`discover_trading_connectors`, and it returns nothing
unless the ``trading`` research module is enabled on the instance.
"""

from __future__ import annotations

import importlib.metadata
from typing import Any

from tessera_control.connector_kit import Connector, DiscoveredConnector

from ._common import trading_scope_problem

TRADING_CONNECTOR_GROUP = "tessera.trading.connectors"


def _entry_points(group: str) -> Any:
    return importlib.metadata.entry_points(group=group)


def discover_trading_connectors() -> tuple[DiscoveredConnector, ...]:
    """Installed Trading-scoped connectors; empty outside the trading platform scope."""
    if trading_scope_problem() is not None:
        return ()
    found = []
    for entry in sorted(_entry_points(TRADING_CONNECTOR_GROUP), key=lambda e: e.name):
        try:
            loaded = entry.load()
            if not (isinstance(loaded, type) and issubclass(loaded, Connector)):
                raise TypeError("entry point is not a Connector subclass")
            if getattr(loaded, "module_scope", None) != "trading":
                raise TypeError("entry point is not trading-scoped")
            found.append(DiscoveredConnector(entry.name, entry.value, loaded))
        except Exception as failure:  # noqa: BLE001 - a broken plugin must not break discovery
            found.append(
                DiscoveredConnector(entry.name, entry.value, None, f"{type(failure).__name__}")
            )
    return tuple(found)
