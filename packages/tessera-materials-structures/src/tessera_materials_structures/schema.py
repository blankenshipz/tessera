"""The canonical structure record: lattice, sites with occupancies, symmetry and origin.

A record describes one full unit cell. Partial occupancy and vacancies are kept as data; an
ordered approximation must say that it is one, name its parent and name how it was enumerated.
A space group claimed by a generator is stored as an unverified claim, apart from anything
computed here.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    field_validator,
    model_validator,
)

from .elements import SPECIES_SYMBOLS
from .errors import StructuresError, coded

OCCUPANCY_TOLERANCE = 1e-6
# Two positions closer than this on every fractional axis are one crystallographic site.
POSITION_TOLERANCE = 1e-3
MIN_CELL_VOLUME = 0.1
MAX_SITES = 20_000

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)]
Finite = Annotated[float, Field(strict=True, allow_inf_nan=False)]
Length = Annotated[float, Field(strict=True, gt=0, le=10_000, allow_inf_nan=False)]
Angle = Annotated[float, Field(strict=True, gt=0, lt=180, allow_inf_nan=False)]
Fraction = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]
Coordinates = tuple[Finite, Finite, Finite]
LatticeSystem = Literal[
    "triclinic", "monoclinic", "orthorhombic", "tetragonal", "rhombohedral", "hexagonal", "cubic"
]


class Record(BaseModel):
    """Base of every record here: immutable, and unknown fields are refused."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class Lattice(Record):
    """Cell parameters. Units are stated on the record, never assumed."""

    a: Length
    b: Length
    c: Length
    alpha: Angle
    beta: Angle
    gamma: Angle
    length_unit: Literal["angstrom"]
    angle_unit: Literal["degree"]

    @model_validator(mode="after")
    def _non_degenerate(self) -> Lattice:
        if self._volume_factor_squared() <= 1e-8:
            raise coded("lattice_degenerate", "the cell angles do not span a volume")
        if self.volume < MIN_CELL_VOLUME:
            raise coded("lattice_degenerate", f"cell volume is below {MIN_CELL_VOLUME} A^3")
        return self

    def _volume_factor_squared(self) -> float:
        ca, cb, cg = (math.cos(math.radians(x)) for x in (self.alpha, self.beta, self.gamma))
        return 1 - ca * ca - cb * cb - cg * cg + 2 * ca * cb * cg

    @property
    def volume(self) -> float:
        """Cell volume in cubic angstrom."""
        return self.a * self.b * self.c * math.sqrt(self._volume_factor_squared())

    @property
    def vectors(self) -> tuple[Coordinates, Coordinates, Coordinates]:
        """Cartesian cell vectors in angstrom: ``a`` along x, ``b`` in the xy plane."""
        ca, cb, cg = (math.cos(math.radians(x)) for x in (self.alpha, self.beta, self.gamma))
        sg = math.sin(math.radians(self.gamma))
        height = math.sqrt(self._volume_factor_squared()) / sg
        return (
            (self.a, 0.0, 0.0),
            (self.b * cg, self.b * sg, 0.0),
            (self.c * cb, self.c * (ca - cb * cg) / sg, self.c * height),
        )


class SpeciesOccupancy(Record):
    symbol: str
    occupancy: Fraction
    oxidation_state: Finite | None = None
    # Set per species when alternatives on one position belong to different disorder groups.
    disorder_group: Text | None = None

    @field_validator("symbol")
    @classmethod
    def _known(cls, value: str) -> str:
        if value not in SPECIES_SYMBOLS:
            raise coded("species_symbol_invalid", f"{value!r} is not an element symbol")
        return value


class Vacancy(Record):
    """The empty share of a site. ``computed`` means one minus the listed occupancies."""

    occupancy: Fraction
    source: Literal["declared", "computed"]


class Site(Record):
    """One position. A site whose occupancies sum below one always carries a vacancy record."""

    label: Text
    fractional_coordinates: Coordinates
    species: Annotated[tuple[SpeciesOccupancy, ...], Field(min_length=1, max_length=64)]
    vacancy: Vacancy | None = None
    site_disorder_group: Text | None = None

    @model_validator(mode="after")
    def _occupancies(self) -> Site:
        keys = [(s.symbol, s.oxidation_state, s.disorder_group) for s in self.species]
        if len(set(keys)) != len(keys):
            raise coded("site_species_repeated", f"site {self.label} lists a species twice")
        total = self.occupied
        if total > 1 + OCCUPANCY_TOLERANCE:
            raise coded(
                "occupancy_exceeds_one", f"site {self.label} occupancies sum to {total:.6g}"
            )
        empty = 1 - total
        if self.vacancy is None:
            if empty > OCCUPANCY_TOLERANCE:
                record = Vacancy(occupancy=empty, source="computed")
                object.__setattr__(self, "vacancy", record)
        elif abs(self.vacancy.occupancy - empty) > OCCUPANCY_TOLERANCE:
            raise coded(
                "vacancy_mismatch",
                f"site {self.label} vacancy {self.vacancy.occupancy:.6g} and occupancies"
                f" {total:.6g} do not sum to one",
            )
        return self

    @property
    def occupied(self) -> float:
        return math.fsum(item.occupancy for item in self.species)

    @property
    def is_disordered(self) -> bool:
        return len(self.species) > 1 or self.vacancy is not None


class SymmetryRecord(Record):
    """What was computed, with tolerance and tool version, apart from what was claimed.

    ``computed_space_group`` is None unless a tool really determined it.
    ``computed_lattice_system`` is the system of the cell *as given*: a primitive cell of a
    centred lattice shows lower symmetry than its conventional cell.
    ``claim_matches_cell_metric`` only says whether the cell shape permits the claimed group
    in its conventional setting; it never verifies the claim.
    """

    computed_space_group: Text | None = None
    computed_lattice_system: LatticeSystem
    length_tolerance_angstrom: Annotated[float, Field(strict=True, gt=0, le=1)]
    angle_tolerance_degree: Annotated[float, Field(strict=True, gt=0, le=5)]
    tool_version: Text
    generator_claimed_space_group: Text | None = None
    generator_claimed_space_group_number: (
        Annotated[int, Field(strict=True, ge=1, le=230)] | None
    ) = None
    claim_status: Literal["unverified"] = "unverified"
    claim_matches_cell_metric: StrictBool | None = None


class Origin(Record):
    source: Text
    generator: Text | None = None
    created_at: AwareDatetime
    parent_structure_id: Text | None = None
    enumeration_method: Text | None = None


class Structure(Record):
    """One full unit cell. ``representation`` says whether disorder was ordered away."""

    schema_version: Literal["1"] = "1"
    structure_id: Text
    representation: Literal["as_reported", "ordered_approximation"] = "as_reported"
    lattice: Lattice
    sites: Annotated[tuple[Site, ...], Field(min_length=1, max_length=MAX_SITES)]
    periodicity: tuple[StrictBool, StrictBool, StrictBool]
    charge: Finite | None = None
    spin_multiplicity: Annotated[int, Field(strict=True, ge=1)] | None = None
    symmetry: SymmetryRecord
    origin: Origin

    @model_validator(mode="after")
    def _coherent(self) -> Structure:
        labels = [site.label for site in self.sites]
        if len(set(labels)) != len(labels):
            raise coded("site_label_repeated", "site labels must be unique")
        index = PositionIndex(self.periodicity)
        for number, site in enumerate(self.sites):
            other = index.find(site.fractional_coordinates)
            if other is not None:
                raise coded(
                    "sites_coincide",
                    f"sites {self.sites[other].label} and {site.label} share one position;"
                    " list their species on one site",
                )
            index.add(site.fractional_coordinates, number)
        origin = self.origin
        if origin.parent_structure_id == self.structure_id:
            raise coded("parent_is_self", "a structure cannot be its own parent")
        if self.representation == "ordered_approximation":
            if origin.parent_structure_id is None or origin.enumeration_method is None:
                raise coded(
                    "ordered_approximation_unlinked",
                    "an ordered approximation needs parent_structure_id and enumeration_method",
                )
            if self.is_disordered:
                raise coded(
                    "ordered_approximation_disordered",
                    "an ordered approximation still has partial occupancies",
                )
        elif origin.enumeration_method is not None:
            raise coded(
                "ordered_approximation_undeclared",
                "enumeration_method is set but representation is not ordered_approximation",
            )
        return self

    @property
    def is_disordered(self) -> bool:
        return any(site.is_disordered for site in self.sites)


class PositionIndex:
    """Finds a stored position within ``POSITION_TOLERANCE``, wrapping periodic axes."""

    def __init__(self, periodicity: tuple[bool, bool, bool] = (True, True, True)) -> None:
        self._periodic = periodicity
        self._count = int(1 / POSITION_TOLERANCE)
        self._cells: dict[tuple[int, ...], list[tuple[Coordinates, int]]] = {}

    def _bin(self, position: Iterable[float]) -> tuple[int, ...]:
        return tuple(
            math.floor((x % 1.0 if wrap else x) * self._count) % self._count
            if wrap
            else math.floor(x * self._count)
            for x, wrap in zip(position, self._periodic, strict=True)
        )

    def add(self, position: Coordinates, value: int) -> None:
        self._cells.setdefault(self._bin(position), []).append((position, value))

    def _close(self, first: Coordinates, second: Coordinates) -> bool:
        for x, y, wrap in zip(first, second, self._periodic, strict=True):
            gap = x - y
            if wrap:
                gap -= round(gap)
            if abs(gap) > POSITION_TOLERANCE:
                return False
        return True

    def find(self, position: Coordinates) -> int | None:
        i, j, k = self._bin(position)
        for di in (0, -1, 1):
            for dj in (0, -1, 1):
                for dk in (0, -1, 1):
                    key = tuple(
                        n % self._count if wrap else n
                        for n, wrap in zip((i + di, j + dj, k + dk), self._periodic, strict=True)
                    )
                    for other, value in self._cells.get(key, ()):
                        if self._close(position, other):
                            return value
        return None


def check_derivation(child: Structure, parent: Structure) -> None:
    """Refuse a child that does not link to ``parent`` or silently drops its disorder."""
    if child.origin.parent_structure_id != parent.structure_id:
        raise StructuresError(
            "parent_link_mismatch",
            f"{child.structure_id} does not name {parent.structure_id} as its parent",
        )
    if (
        parent.is_disordered
        and not child.is_disordered
        and child.representation != "ordered_approximation"
    ):
        raise StructuresError(
            "partial_occupancy_dropped",
            f"{child.structure_id} orders the disordered {parent.structure_id} without being"
            " declared an ordered approximation",
        )
    if child.representation == "ordered_approximation" and not parent.is_disordered:
        raise StructuresError(
            "parent_not_disordered", f"{parent.structure_id} has no disorder to approximate"
        )


def require_evaluator_inputs(
    structure: Structure, *, charge: bool = False, spin: bool = False
) -> None:
    """Refuse a structure missing the charge or spin a given evaluator needs."""
    if charge and structure.charge is None:
        raise StructuresError("charge_required", "this evaluator needs an explicit charge")
    if spin and structure.spin_multiplicity is None:
        raise StructuresError("spin_required", "this evaluator needs an explicit spin_multiplicity")


def structure_digest(structure: Structure) -> str:
    """sha256 of the physical content: everything except id, symmetry record and origin."""
    payload = structure.model_dump(mode="json", exclude={"structure_id", "symmetry", "origin"})
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode()).hexdigest()
