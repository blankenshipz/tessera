"""Standard Industrial Classification (SIC) codes: normalisation and a fixed sector mapping.

EDGAR states a filer's four-digit SIC code. Its first two digits are the *major group*, and
ranges of major groups form the standard *divisions*, used here as sectors. The mapping is a
constant table: it reads nothing, and one code always gives one answer. A missing or malformed
code, and a major group outside every division, is the explicit value ``unmapped``; it is never
guessed. Standard library only.

EDGAR also uses a few codes of its own. They follow the same ranges: 6770 (blank check) is
finance, 8888 (foreign governments) falls in services, and 9995 (non-operating establishments)
is nonclassifiable.
"""

from __future__ import annotations

import re
from typing import Any

__all__ = ["SIC_DIVISIONS", "UNMAPPED", "normalize_sic", "sic_major_group", "sic_sector"]

UNMAPPED = "unmapped"
# (first major group, last major group, sector). Major groups 18-19, 68-69, 90 and 00 belong to
# no division. 99 is its own division, so public administration ends at 98.
SIC_DIVISIONS: tuple[tuple[int, int, str], ...] = (
    (1, 9, "agriculture_forestry_fishing"),
    (10, 14, "mining"),
    (15, 17, "construction"),
    (20, 39, "manufacturing"),
    (40, 49, "transportation_communications_utilities"),
    (50, 51, "wholesale_trade"),
    (52, 59, "retail_trade"),
    (60, 67, "finance_insurance_real_estate"),
    (70, 89, "services"),
    (91, 98, "public_administration"),
    (99, 99, "nonclassifiable"),
)
_CODE = re.compile(r"[0-9]{1,4}")


def normalize_sic(value: Any) -> str:
    """A code of one to four digits, as text or an integer, padded to four digits ("100" is
    "0100"). Anything else, ``None`` and "" included, is ""."""
    if isinstance(value, bool) or not isinstance(value, int | str):
        return ""
    if isinstance(value, int):
        return f"{value:04d}" if 0 <= value <= 9999 else ""
    text = value.strip()
    return text.zfill(4) if _CODE.fullmatch(text) else ""


def sic_sector(value: Any) -> str:
    """The division holding the code's major group, or ``unmapped``."""
    code = normalize_sic(value)
    if code:
        group = int(code[:2])
        for first, last, sector in SIC_DIVISIONS:
            if first <= group <= last:
                return sector
    return UNMAPPED


def sic_major_group(value: Any) -> str:
    """The two-digit major group ("3571" is "35"), or ``unmapped`` where no division has it."""
    return UNMAPPED if sic_sector(value) == UNMAPPED else normalize_sic(value)[:2]
