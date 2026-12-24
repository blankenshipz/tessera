"""CIF import. CIF is only an import format: the typed ``Structure`` is the canonical record
and the original bytes are kept verbatim with their sha256.

Atom rows usually list the asymmetric unit, so they are expanded with the symmetry operations
the file lists. A file that claims a space group other than P1 but lists no operations is
refused: its cell contents are unknown. A caller who knows that the rows already are the full
cell says so with ``sites_are_full_cell=True``.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from fractions import Fraction as Ratio
from typing import Annotated, Any

from pydantic import ConfigDict, StringConstraints, ValidationError, model_validator

from .elements import SPECIES_SYMBOLS
from .errors import StructuresError, coded, first_problem
from .schema import (
    MAX_SITES,
    Coordinates,
    Lattice,
    Origin,
    PositionIndex,
    Record,
    Site,
    SpeciesOccupancy,
    Structure,
)
from .symmetry import DEFAULT_ANGLE_TOLERANCE, DEFAULT_LENGTH_TOLERANCE, symmetry_record

MAX_CIF_BYTES = 10_000_000
MAX_OPERATIONS = 192

_NUMBER = re.compile(r"([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)(?:\((\d+)\))?")
_TYPE_SYMBOL = re.compile(r"([A-Z][a-z]?)(?:(\d*)([+-]))?")
_TERM = re.compile(r"([+-]?)(?:([xyz])|(\d+(?:\.\d+)?|\.\d+)(?:/(\d+))?)")
_OPERATION_TAGS = ("_space_group_symop_operation_xyz", "_symmetry_equiv_pos_as_xyz")
_NAME_TAGS = (
    "_space_group_name_h-m_alt",
    "_symmetry_space_group_name_h-m",
    "_space_group_name_h-m",
    "_space_group_name_hall",
    "_symmetry_space_group_name_hall",
)
_NUMBER_TAGS = ("_space_group_it_number", "_symmetry_int_tables_number")

Operation = tuple[tuple[tuple[int, int, int], Ratio], ...]


class CifError(StructuresError):
    """The CIF is malformed or cannot be imported without guessing."""


class ImportedCif(Record):
    """The typed structure together with the exact bytes it was read from."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, ser_json_bytes="base64", val_json_bytes="base64"
    )

    structure: Structure
    block_name: str
    original_bytes: bytes
    original_sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]

    @model_validator(mode="after")
    def _digest_matches(self) -> ImportedCif:
        if hashlib.sha256(self.original_bytes).hexdigest() != self.original_sha256:
            raise coded("original_digest_mismatch", "original_sha256 does not match the bytes")
        return self


# -- syntax --------------------------------------------------------------------------------


def _tokens(text: str) -> Iterator[tuple[str, str]]:
    """``(kind, value)`` pairs; kind is ``word`` for bare words and ``text`` for quoted ones."""
    lines = text.splitlines()
    number = 0
    while number < len(lines):
        line = lines[number]
        number += 1
        if line.startswith(";"):
            parts = [line[1:]]
            while number < len(lines) and not lines[number].startswith(";"):
                parts.append(lines[number])
                number += 1
            if number == len(lines):
                raise CifError("cif_malformed", "a semicolon text field is not closed")
            yield "text", "\n".join(parts)
            # Anything after the closing semicolon is read as an ordinary line.
            lines[number] = " " + lines[number][1:]
            continue
        at = 0
        while at < len(line):
            char = line[at]
            if char.isspace():
                at += 1
            elif char == "#":
                break
            elif char in "'\"":
                end = at + 1
                while True:
                    end = line.find(char, end)
                    if end < 0:
                        raise CifError("cif_malformed", f"line {number}: a quote is not closed")
                    if end + 1 == len(line) or line[end + 1].isspace():
                        break
                    end += 1
                yield "text", line[at + 1 : end]
                at = end + 1
            else:
                end = at
                while end < len(line) and not line[end].isspace():
                    end += 1
                yield "word", line[at:end]
                at = end


def _tag(word: str) -> str:
    return word.lower().replace(".", "_")


class _Block:
    def __init__(self, name: str) -> None:
        self.name = name
        self.items: dict[str, str | None] = {}
        self.loops: list[tuple[list[str], list[list[str | None]]]] = []
        self._seen: set[str] = set()

    def claim(self, tag: str) -> str:
        if tag in self._seen:
            raise CifError("cif_malformed", f"{tag} appears twice")
        self._seen.add(tag)
        return tag

    def value(self, *tags: str) -> str | None:
        for tag in tags:
            if self.items.get(tag) is not None:
                return self.items[tag]
            for names, rows in self.loops:
                if tag in names and len(rows) == 1 and rows[0][names.index(tag)] is not None:
                    return rows[0][names.index(tag)]
        return None

    def loop_with(self, tag: str) -> tuple[list[str], list[list[str | None]]] | None:
        return next((loop for loop in self.loops if tag in loop[0]), None)

    def column(self, *tags: str) -> list[str | None]:
        for tag in tags:
            loop = self.loop_with(tag)
            if loop is not None:
                return [row[loop[0].index(tag)] for row in loop[1]]
            if self.items.get(tag) is not None:
                return [self.items[tag]]
        return []


def _read_block(text: str) -> _Block:
    tokens = list(_tokens(text))
    block: _Block | None = None
    at = 0

    def is_value(index: int) -> bool:
        if index >= len(tokens):
            return False
        kind, word = tokens[index]
        return kind == "text" or not (
            word.startswith("_") or word.lower().startswith(("data_", "loop_", "save_"))
        )

    def value(index: int) -> str | None:
        # "?" (unknown) is kept so that callers can tell it from "." (not applicable).
        kind, word = tokens[index]
        return None if kind == "word" and word == "." else word

    while at < len(tokens):
        kind, word = tokens[at]
        lowered = word.lower()
        if kind == "word" and lowered.startswith("data_"):
            if block is not None:
                raise CifError("cif_multiple_blocks", "import one data block at a time")
            block = _Block(word[5:])
            at += 1
        elif block is None:
            raise CifError("cif_malformed", "content appears before a data_ block")
        elif kind == "word" and lowered == "loop_":
            at += 1
            names = []
            while at < len(tokens) and tokens[at][0] == "word" and tokens[at][1].startswith("_"):
                names.append(block.claim(_tag(tokens[at][1])))
                at += 1
            values = []
            while is_value(at):
                values.append(value(at))
                at += 1
            if not names or not values or len(values) % len(names):
                raise CifError("cif_malformed", f"a loop is incomplete: {', '.join(names)[:200]}")
            width = len(names)
            block.loops.append(
                (names, [values[i : i + width] for i in range(0, len(values), width)])
            )
        elif kind == "word" and word.startswith("_"):
            if not is_value(at + 1):
                raise CifError("cif_malformed", f"{word[:200]} has no value")
            block.items[block.claim(_tag(word))] = value(at + 1)
            at += 2
        else:
            raise CifError("cif_malformed", f"unexpected {word[:80]!r}")
    if block is None:
        raise CifError("cif_malformed", "there is no data_ block")
    return block


def parse_cif_number(text: str | None) -> tuple[float, float | None]:
    """``5.432(1)`` as ``(5.432, 0.001)``; the uncertainty is None when not given."""
    match = None if text is None else _NUMBER.fullmatch(text)
    if match is None:
        raise CifError("cif_number_invalid", f"{text!r} is not a number")
    digits, uncertainty = match.groups()
    if uncertainty is None:
        return float(digits), None
    mantissa, _, exponent = digits.lower().partition("e")
    places = len(mantissa.partition(".")[2])
    return float(digits), float(f"{uncertainty}e{int(exponent or 0) - places}")


# -- symmetry operations ---------------------------------------------------------------------


def _operation(text: str | None) -> Operation:
    parts = re.sub(r"\s", "", text or "").lower().split(",")
    if len(parts) != 3:
        raise CifError("cif_symmetry_operation_invalid", f"{text!r}")
    rows = []
    for part in parts:
        factors, shift, at = [0, 0, 0], Ratio(0), 0
        while at < len(part):
            match = _TERM.match(part, at)
            if match is None or (at > 0 and not match.group(1)):
                raise CifError("cif_symmetry_operation_invalid", f"{text!r}")
            sign = -1 if match.group(1) == "-" else 1
            if match.group(2):
                factors["xyz".index(match.group(2))] += sign
            else:
                if match.group(4) is not None and int(match.group(4)) == 0:
                    raise CifError("cif_symmetry_operation_invalid", f"{text!r}")
                shift += sign * Ratio(match.group(3)) / int(match.group(4) or 1)
            at = match.end()
        rows.append(((factors[0], factors[1], factors[2]), shift))
    (a, b, c), (d, e, f), (g, h, i) = (row[0] for row in rows)
    if abs(a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)) != 1:
        raise CifError("cif_symmetry_operation_invalid", f"{text!r} is not a symmetry operation")
    return tuple(rows)


def _apply(operation: Operation, position: Coordinates) -> Coordinates:
    x, y, z = (
        (sum(f * p for f, p in zip(factors, position, strict=True)) + float(shift)) % 1.0
        for factors, shift in operation
    )
    return x, y, z


_IDENTITY = _operation("x,y,z")


def _operations(block: _Block, *, full_cell: bool, name: str | None, number: int | None):
    if full_cell:
        return [_IDENTITY]
    listed = [_operation(item) for item in block.column(*_OPERATION_TAGS)]
    if len(listed) > MAX_OPERATIONS:
        raise CifError("cif_too_large", f"more than {MAX_OPERATIONS} symmetry operations")
    if listed:
        if _IDENTITY not in listed:
            raise CifError("cif_symmetry_operation_invalid", "the identity is not listed")
        return listed
    is_p1 = re.sub(r"[\s_]", "", name or "P1").upper() == "P1" and number in (None, 1)
    if not is_p1:
        raise CifError(
            "cif_symmetry_operations_missing",
            "the file claims a space group but lists no symmetry operations, so its full cell"
            " is unknown; pass sites_are_full_cell=True only if every atom of the cell is listed",
        )
    return [_IDENTITY]


# -- atom rows -----------------------------------------------------------------------------


def _species(symbol: str | None, label: str) -> tuple[str, float | None]:
    """Element and optional charge from ``Fe3+``; from the label when no type is given."""
    if symbol is not None:
        match = _TYPE_SYMBOL.fullmatch(symbol)
        if match is None or match.group(1) not in SPECIES_SYMBOLS:
            raise CifError("species_symbol_invalid", f"atom {label}: {symbol!r}")
        element, digits, sign = match.groups()
        if sign is None:
            return element, None
        return element, float(digits or 1) * (1 if sign == "+" else -1)
    for size in (2, 1):
        if label[:size] in SPECIES_SYMBOLS:
            return label[:size], None
    raise CifError("species_symbol_invalid", f"atom {label} has no readable element")


def _known(text: str | None) -> str | None:
    return None if text in (None, "?") else text


def _sites(block: _Block, operations: list[Operation]) -> list[dict[str, Any]]:
    loop = block.loop_with("_atom_site_fract_x")
    if loop is None:
        raise CifError("cif_atom_sites_missing", "there is no _atom_site_fract_x loop")
    names, rows = loop
    for axis in "yz":
        if f"_atom_site_fract_{axis}" not in names:
            raise CifError("cif_atom_sites_missing", f"there is no _atom_site_fract_{axis}")

    def cell(row: list[str | None], tag: str) -> str | None:
        return row[names.index(tag)] if tag in names else None

    sites: list[dict[str, Any]] = []
    index = PositionIndex()
    used: set[str] = set()
    for row_number, row in enumerate(rows, 1):
        symbol = _known(cell(row, "_atom_site_type_symbol"))
        label = _known(cell(row, "_atom_site_label")) or f"{symbol or 'site'}{row_number}"
        element, charge = _species(symbol, label)
        x, y, z = (parse_cif_number(cell(row, f"_atom_site_fract_{axis}"))[0] for axis in "xyz")
        raw = cell(row, "_atom_site_occupancy")
        if raw == "?":
            raise CifError("cif_occupancy_unknown", f"atom {label} has an unknown occupancy")
        occupancy = 1.0 if raw is None else parse_cif_number(raw)[0]
        group = _known(cell(row, "_atom_site_disorder_group"))
        species = {
            "symbol": element,
            "occupancy": occupancy,
            "oxidation_state": charge,
            "disorder_group": group,
        }
        orbit = PositionIndex()
        for operation in operations:
            position = _apply(operation, (x, y, z))
            if orbit.find(position) is not None:
                continue
            orbit.add(position, 0)
            found = index.find(position)
            if found is not None:
                sites[found]["species"].append(species)
                continue
            name, copy = label, 1
            while name in used:
                copy += 1
                name = f"{label}_{copy}"
            used.add(name)
            index.add(position, len(sites))
            sites.append({"label": name, "position": position, "species": [species]})
            if len(sites) > MAX_SITES:
                raise CifError("cif_too_large", f"more than {MAX_SITES} sites in the cell")
    return sites


def _site(raw: dict[str, Any]) -> Site:
    groups = {item["disorder_group"] for item in raw["species"]}
    return Site(
        label=raw["label"],
        fractional_coordinates=raw["position"],
        species=tuple(SpeciesOccupancy(**item) for item in raw["species"]),
        site_disorder_group=next(iter(groups)) if len(groups) == 1 else None,
    )


# -- import --------------------------------------------------------------------------------


def import_cif(
    data: bytes | str,
    *,
    source: str = "cif",
    generator: str | None = None,
    structure_id: str | None = None,
    created_at: datetime | None = None,
    sites_are_full_cell: bool = False,
    length_tolerance: float = DEFAULT_LENGTH_TOLERANCE,
    angle_tolerance: float = DEFAULT_ANGLE_TOLERANCE,
) -> ImportedCif:
    """Import one data block; raises ``CifError`` with a stable code on any problem.

    ``structure_id`` defaults to an id made from the sha256 of the bytes and ``created_at``
    to the current time.
    """
    original = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    if len(original) > MAX_CIF_BYTES:
        raise CifError("cif_too_large", f"more than {MAX_CIF_BYTES} bytes")
    digest = hashlib.sha256(original).hexdigest()
    try:
        text = original.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise CifError("cif_malformed", "the file is not UTF-8 text") from None
    block = _read_block(text)
    cell: dict[str, float] = {}
    for field, tag in (
        ("a", "_cell_length_a"),
        ("b", "_cell_length_b"),
        ("c", "_cell_length_c"),
        ("alpha", "_cell_angle_alpha"),
        ("beta", "_cell_angle_beta"),
        ("gamma", "_cell_angle_gamma"),
    ):
        value = _known(block.value(tag))
        if value is None:
            raise CifError("cif_cell_missing", f"{tag} is missing")
        cell[field] = parse_cif_number(value)[0]
    name = next((v for tag in _NAME_TAGS if (v := _known(block.value(tag)))), None)
    number_text = next((v for tag in _NUMBER_TAGS if (v := _known(block.value(tag)))), None)
    if number_text is not None and not (
        re.fullmatch(r"[0-9]{1,3}", number_text) and 1 <= int(number_text) <= 230
    ):
        raise CifError("cif_space_group_invalid", f"{number_text[:40]!r} is not 1 to 230")
    number = None if number_text is None else int(number_text)
    operations = _operations(block, full_cell=sites_are_full_cell, name=name, number=number)
    raw_sites = _sites(block, operations)
    try:
        lattice = Lattice(**cell, length_unit="angstrom", angle_unit="degree")
        structure = Structure(
            structure_id=structure_id or f"cif-{digest[:32]}",
            lattice=lattice,
            sites=tuple(_site(item) for item in raw_sites),
            periodicity=(True, True, True),
            symmetry=symmetry_record(
                lattice,
                claimed_space_group=name,
                claimed_number=number,
                length_tolerance=length_tolerance,
                angle_tolerance=angle_tolerance,
            ),
            origin=Origin(
                source=source, generator=generator, created_at=created_at or datetime.now(UTC)
            ),
        )
        return ImportedCif(
            structure=structure,
            block_name=block.name,
            original_bytes=original,
            original_sha256=digest,
        )
    except ValidationError as error:
        raise CifError(*first_problem(error)) from error
