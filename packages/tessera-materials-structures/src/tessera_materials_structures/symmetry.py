"""Lattice-system check of a cell's shape. This is not a space-group determination."""

from __future__ import annotations

from .schema import Lattice, LatticeSystem, SymmetryRecord

TOOL_VERSION = "tessera-materials-structures/0.1.0"
DEFAULT_LENGTH_TOLERANCE = 0.01
DEFAULT_ANGLE_TOLERANCE = 0.1

# Crystal systems whose conventional cell a given cell shape satisfies.
_PERMITS: dict[str, frozenset[str]] = {
    "triclinic": frozenset({"triclinic"}),
    "monoclinic": frozenset({"triclinic", "monoclinic"}),
    "orthorhombic": frozenset({"triclinic", "monoclinic", "orthorhombic"}),
    "tetragonal": frozenset({"triclinic", "monoclinic", "orthorhombic", "tetragonal"}),
    "rhombohedral": frozenset({"triclinic", "trigonal"}),
    "hexagonal": frozenset({"triclinic", "monoclinic", "trigonal", "hexagonal"}),
    "cubic": frozenset(
        {"triclinic", "monoclinic", "orthorhombic", "tetragonal", "trigonal", "cubic"}
    ),
}
_LAST_NUMBER = (
    (2, "triclinic"),
    (15, "monoclinic"),
    (74, "orthorhombic"),
    (142, "tetragonal"),
    (167, "trigonal"),
    (194, "hexagonal"),
    (230, "cubic"),
)


def crystal_system(space_group_number: int) -> str:
    """The crystal system of an International Tables space-group number."""
    if not 1 <= space_group_number <= 230:
        raise ValueError("a space-group number is 1 to 230")
    return next(name for last, name in _LAST_NUMBER if space_group_number <= last)


def lattice_system(
    lattice: Lattice,
    *,
    length_tolerance: float = DEFAULT_LENGTH_TOLERANCE,
    angle_tolerance: float = DEFAULT_ANGLE_TOLERANCE,
) -> LatticeSystem:
    """The highest lattice system the cell as given satisfies within the tolerances."""
    lengths = (lattice.a, lattice.b, lattice.c)
    angles = (lattice.alpha, lattice.beta, lattice.gamma)

    def same(i: int, j: int) -> bool:
        return abs(lengths[i] - lengths[j]) <= length_tolerance

    def is_angle(i: int, value: float) -> bool:
        return abs(angles[i] - value) <= angle_tolerance

    # Angle i lies between the two axes other than i.
    pairs = ((0, 1, 2), (1, 0, 2), (2, 0, 1))
    right = [is_angle(i, 90) for i in range(3)]
    all_equal = same(0, 1) and same(1, 2) and same(0, 2)
    if all(right):
        if all_equal:
            return "cubic"
        return "tetragonal" if any(same(j, k) for _, j, k in pairs) else "orthorhombic"
    if any(is_angle(i, 120) and right[j] and right[k] and same(j, k) for i, j, k in pairs):
        return "hexagonal"
    if all_equal and max(angles) - min(angles) <= angle_tolerance:
        return "rhombohedral"
    return "monoclinic" if sum(right) == 2 else "triclinic"


def symmetry_record(
    lattice: Lattice,
    *,
    claimed_space_group: str | None = None,
    claimed_number: int | None = None,
    length_tolerance: float = DEFAULT_LENGTH_TOLERANCE,
    angle_tolerance: float = DEFAULT_ANGLE_TOLERANCE,
) -> SymmetryRecord:
    """Compute the lattice system and store any claimed space group as an unverified claim."""
    system = lattice_system(
        lattice, length_tolerance=length_tolerance, angle_tolerance=angle_tolerance
    )
    return SymmetryRecord(
        computed_lattice_system=system,
        length_tolerance_angstrom=length_tolerance,
        angle_tolerance_degree=angle_tolerance,
        tool_version=TOOL_VERSION,
        generator_claimed_space_group=claimed_space_group,
        generator_claimed_space_group_number=claimed_number,
        claim_matches_cell_metric=(
            None if claimed_number is None else crystal_system(claimed_number) in _PERMITS[system]
        ),
    )
