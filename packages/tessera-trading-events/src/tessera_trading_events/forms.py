"""EDGAR form families and Form 8-K item codes."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from ._common import EventsRefused

OTHER = "OTHER"

# Family -> the exact EDGAR form names in it, without the "/A" of an amendment. Anything not
# listed is ``OTHER`` and is named in the audit, never guessed from a prefix.
_FAMILIES: dict[str, tuple[str, ...]] = {
    "10-K": ("10-K", "10-K405", "10-KSB", "10-KSB40", "10-KT"),
    "10-Q": ("10-Q", "10-QSB", "10-QT"),
    "8-K": ("8-K", "8-K12B", "8-K12G3", "8-K15D5"),
    "20-F": ("20-F",),
    "40-F": ("40-F",),
    "6-K": ("6-K",),
    "NT 10-K": ("NT 10-K",),
    "NT 10-Q": ("NT 10-Q",),
    "S-1": ("S-1", "S-1MEF"),
    "S-3": ("S-3", "S-3ASR", "S-3D", "S-3MEF"),
    "S-4": ("S-4", "S-4MEF"),
    "S-8": ("S-8",),
    "424B": tuple(f"424B{n}" for n in range(1, 9)),
    # EDGAR renamed these two to "SCHEDULE 13D" and "SCHEDULE 13G" in December 2024.
    "SC 13D": ("SC 13D", "SCHEDULE 13D"),
    "SC 13G": ("SC 13G", "SCHEDULE 13G"),
    "SC TO": ("SC TO-C", "SC TO-I", "SC TO-T"),
    "SC 14D9": ("SC 14D9",),
    "13F-HR": ("13F-HR",),
    "3": ("3",),
    "4": ("4",),
    "5": ("5",),
    "144": ("144",),
    "DEF 14A": ("DEF 14A",),
    "DEFA14A": ("DEFA14A",),
    "DEFM14A": ("DEFM14A",),
    "PRE 14A": ("PRE 14A",),
    "25": ("25", "25-NSE"),
    "15": ("15-12B", "15-12G", "15-15D"),
}
_FAMILY_OF = {name: family for family, names in _FAMILIES.items() for name in names}

FORM_FAMILIES: tuple[str, ...] = (*_FAMILIES, OTHER)

# Kind -> every exact EDGAR form name counted under it: the families above, and each one's
# amendments under ``<family>/A``. ``OTHER`` is open-ended, so it has no entry.
KIND_FORMS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        f"{family}{suffix}": tuple(f"{name}{suffix}" for name in names)
        for family, names in _FAMILIES.items()
        for suffix in ("", "/A")
    }
)

# The numbering in force since 23 August 2004, with the items added later.
ITEM_CODES: tuple[str, ...] = (
    *("1.01", "1.02", "1.03", "1.04", "1.05"),
    *("2.01", "2.02", "2.03", "2.04", "2.05", "2.06"),
    *("3.01", "3.02", "3.03"),
    *("4.01", "4.02"),
    *("5.01", "5.02", "5.03", "5.04", "5.05", "5.06", "5.07", "5.08"),
    *("6.01", "6.02", "6.03", "6.04", "6.05", "6.06"),
    *("7.01", "8.01", "9.01"),
)
_KNOWN_ITEMS = frozenset(ITEM_CODES)
_ITEM = re.compile(r"[0-9]\.[0-9]{2}")
_LEGACY_ITEM = re.compile(r"[1-9]|1[0-2]")  # "Item 5", as numbered before 23 August 2004


def form_kind(form: str) -> str:
    """The family of an EDGAR form name, with ``/A`` kept for an amendment: ``10-K405/A`` is
    ``10-K/A``. A form in no family is ``OTHER`` (or ``OTHER/A``)."""
    if not isinstance(form, str):
        raise EventsRefused("parameter_invalid", "form must be text")
    name = " ".join(form.upper().split())
    base = name.removesuffix("/A").rstrip()
    return _FAMILY_OF.get(base, OTHER) + ("/A" if base != name else "")


@dataclass(frozen=True)
class ItemParse:
    """One 8-K's items. ``status`` is ``parsed`` only when every token is a known code."""

    status: str  # parsed, missing, malformed or unknown
    reason: str  # "" when parsed
    codes: tuple[str, ...] = ()  # the recognised codes, sorted, once each
    malformed: tuple[str, ...] = ()
    unknown: tuple[str, ...] = ()


def parse_items(text: str | None, *, truncated: bool = False) -> ItemParse:
    """Parse an ``items`` cell such as ``"9.01, 2.02"``.

    Order, repeats, surrounding spaces and stray commas do not matter. When tokens have several
    problems the status is the worst one: malformed, then unknown. ``truncated`` marks a cell
    that was cut to a length limit, so it may lack items: it is malformed."""
    if text is not None and not isinstance(text, str):
        raise EventsRefused("parameter_invalid", "items must be text or None")
    tokens = sorted({token.strip() for token in (text or "").split(",")} - {""})
    if not tokens and not truncated:
        return ItemParse("missing", "items_missing")
    codes = tuple(t for t in tokens if t in _KNOWN_ITEMS)
    rest = [t for t in tokens if t not in _KNOWN_ITEMS]
    unknown = tuple(t for t in rest if _ITEM.fullmatch(t) or _LEGACY_ITEM.fullmatch(t))
    malformed = tuple(t for t in rest if t not in unknown)
    if malformed:
        status, reason = "malformed", "item_token_malformed"
    elif truncated:
        status, reason = "malformed", "items_truncated"
    elif unknown:
        legacy = all(_LEGACY_ITEM.fullmatch(t) for t in unknown)
        status, reason = "unknown", "item_number_legacy" if legacy else "item_code_unknown"
    else:
        status, reason = "parsed", ""
    return ItemParse(status, reason, codes, malformed, unknown)
