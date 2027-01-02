"""Security types: one name for each vendor spelling, and what a universe may hold.

**The metadata is not point-in-time.** A vendor states a name's type once, as last known, so a
mapping ``entity -> type`` may say what was learned after a session. It is used only to leave
instruments out of a universe, and it can be wrong: count what it removed before you rely on it.

**Normalising.** Labels are compared without case, spaces or punctuation. ``CS``, ``Common Stock``
and ``common_equity`` are all ``common_stock``. Depositary receipts are their own type, ``adr``,
also when they represent common shares. A label this module does not know, such as a bare
``equity``, which some vendors give to funds too, is ``unknown``: it is never guessed to be common.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from ._common import PanelRefused

COMMON_STOCK = "common_stock"
UNKNOWN = "unknown"

COMMON_EQUITY_ONLY = "common_equity_only"
ALL_TYPES = "all"
CUSTOM = "custom"
NOT_APPLIED = "not_applied"
POLICIES = (COMMON_EQUITY_ONLY, ALL_TYPES)
UNKNOWN_ACTIONS = ("exclude", "include", "refuse")

_LABELS = {
    COMMON_STOCK: (
        "cs, common, common stock, common stocks, common equity, common share, common shares, "
        "ordinary share, ordinary shares, os"
    ),
    "etf": "etf, etfs, exchange traded fund, exchange traded funds, ets, etv, etp",
    "etn": "etn, etns, exchange traded note, exchange traded notes",
    "adr": (
        "adr, ads, adrc, adrp, adrr, adrw, gdr, american depositary receipt, "
        "american depositary share, american depositary shares, depositary receipt"
    ),
    "closed_end_fund": "cef, closed end fund, closed end funds",
    "mutual_fund": "mf, mutual fund, mutual funds, open end fund",
    "fund": "fund, funds",
    "preferred": "pfd, preferred, preferred stock, preferred share, preferred shares, preference",
    "warrant": "warrant, warrants, wt",
    "unit": "unit, units",
    "right": "right, rights",
}
SECURITY_TYPES = tuple(_LABELS)


def _key(label: str) -> str:
    return re.sub(r"[^a-z0-9]", "", label.lower())


_BY_KEY = {
    _key(label): kind for kind, labels in _LABELS.items() for label in (kind, *labels.split(","))
}


def normalize_security_type(label: str | None) -> str:
    """One of ``SECURITY_TYPES``, or ``unknown`` for a missing or unrecognised label."""
    return UNKNOWN if label is None else _BY_KEY.get(_key(label), UNKNOWN)


def check_security_types(mapping: Any) -> dict[str, str]:
    """``entity -> label`` as supplied, sorted by entity. An empty label is a type not known. An
    empty mapping is refused: it would remove every name."""
    if (
        not isinstance(mapping, Mapping)
        or not mapping
        or not all(isinstance(k, str) and k and isinstance(v, str) for k, v in mapping.items())
    ):
        raise PanelRefused(
            "security_types_malformed", "security_types must map entities to text, and not be empty"
        )
    return dict(sorted(mapping.items()))


def type_names(values: Any, name: str) -> tuple[str, ...]:
    """Normalised, sorted type names. One that is not recognised is refused, not ignored."""
    if isinstance(values, str | bytes | Mapping) or not isinstance(values, Iterable):
        raise PanelRefused("parameter_invalid", f"{name} must be a list of security types")
    found = set()
    for value in values:
        kind = normalize_security_type(value) if isinstance(value, str) else UNKNOWN
        if kind == UNKNOWN:
            raise PanelRefused(
                "parameter_invalid",
                f"{name}: {value!r} is not one of {', '.join(SECURITY_TYPES)}",
            )
        found.add(kind)
    return tuple(sorted(found))


@dataclass(frozen=True)
class SecurityTypeFilter:
    """A resolved rule. ``allowed=None`` allows every type that is not in ``excluded``."""

    policy: str
    allowed: tuple[str, ...] | None
    excluded: tuple[str, ...]
    unknown: str

    def keeps(self, kind: str) -> bool:
        if kind == UNKNOWN:
            return self.unknown == "include"
        return kind not in self.excluded and (self.allowed is None or kind in self.allowed)


@dataclass(frozen=True)
class SecurityTypeAudit:
    """What the filter did to one session. ``excluded_counts`` holds ``(type, names)`` pairs of
    names that were eligible in every other way; names cut by the universe's size are not in it.
    ``applied`` is ``None`` when no filter ran."""

    applied: SecurityTypeFilter | None = None
    excluded_counts: tuple[tuple[str, int], ...] = ()

    @property
    def policy(self) -> str:
        return NOT_APPLIED if self.applied is None else self.applied.policy

    @property
    def total(self) -> int:
        return sum(count for _, count in self.excluded_counts)

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "security_type_policy": self.policy,
            "excluded_by_security_type": dict(self.excluded_counts),
            "excluded_by_security_type_total": self.total,
        }
        if (rule := self.applied) is not None:
            out["security_type_rule"] = {
                "allowed": None if rule.allowed is None else list(rule.allowed),
                "excluded": list(rule.excluded),
                "unknown": rule.unknown,
            }
        return out
