"""The verified MCP connector catalog (§2.1 of the MCP connector hub specification).

"Verified" means the entry was reviewed in this repository. It claims nothing about a vendor's
server, and an admitted connector is still pinned and quarantined on drift. Every host here is a
reserved example domain, so no entry reaches a real service as shipped.

The entries are Python modules because package data does not include this directory. They are
validated when the package is imported: a bad entry makes the whole catalog unavailable.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from types import MappingProxyType
from typing import Any

from . import github, linear, slack, snowflake
from .model import (
    AuthMode,
    CatalogEntry,
    CatalogError,
    CatalogTool,
    OAuthMetadata,
    ReconcileProbe,
    load_entry,
)
from .naming import NamingError, exposed_names, sealed_policy_hold, slugify, valid_exposed_name

__all__ = [
    "AuthMode",
    "CatalogEntry",
    "CatalogError",
    "CatalogTool",
    "NamingError",
    "OAuthMetadata",
    "ReconcileProbe",
    "catalog_entries",
    "exposed_names",
    "get_entry",
    "held_tools",
    "load_catalog",
    "load_entry",
    "sealed_policy_hold",
    "slugify",
    "valid_exposed_name",
]


def load_catalog(raw_entries: Iterable[Any]) -> Mapping[str, CatalogEntry]:
    """Validated entries by catalog key, with keys, slugs and exposed names unique across them."""
    entries = [load_entry(raw) for raw in raw_entries]
    for what, values in (
        ("catalog key", [entry.catalog_key for entry in entries]),
        ("connector slug", [entry.slug for entry in entries]),
        ("exposed name", [tool.exposed_name for entry in entries for tool in entry.tools]),
    ):
        if len(set(values)) != len(values):
            raise CatalogError(f"two entries share a {what}")
    return MappingProxyType({entry.catalog_key: entry for entry in entries})


_CATALOG = load_catalog((slack.ENTRY, snowflake.ENTRY, github.ENTRY, linear.ENTRY))


def catalog_entries() -> tuple[CatalogEntry, ...]:
    return tuple(_CATALOG.values())


def get_entry(catalog_key: Any) -> CatalogEntry | None:
    """The entry with this key; ``None`` (refuse) if there is none."""
    return _CATALOG.get(catalog_key) if isinstance(catalog_key, str) else None


def held_tools(entry: CatalogEntry) -> Mapping[str, str]:
    """Exposed name to hold code, for the tools that may not be offered (§2.5 point 5)."""
    holds = {tool.exposed_name: sealed_policy_hold(tool.exposed_name) for tool in entry.tools}
    return MappingProxyType({name: code for name, code in holds.items() if code is not None})
