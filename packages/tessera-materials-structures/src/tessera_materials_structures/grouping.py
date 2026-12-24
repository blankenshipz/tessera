"""Composition keys, duplicate detection and polymorph grouping.

Two structures are duplicates when they have the same composition, the same volume per atom
and the same set of local environments, all within the given tolerances. That comparison does
not depend on the choice of origin, axes or supercell. It cannot separate mirror images or
the rare distinct crystals with identical distance sets, so treat a match as "duplicate within
this method", not as proof of identity.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from collections.abc import Sequence
from fractions import Fraction as Ratio
from typing import Annotated

from pydantic import Field

from .elements import element_of
from .errors import StructuresError
from .schema import Record, Structure

MAX_FINGERPRINT_SITES = 1_000
_MAX_DENOMINATOR = 100
_MAX_MULTIPLIER = 10_000


class MatchTolerances(Record):
    volume_per_atom_relative: Annotated[float, Field(gt=0, le=0.5)] = 0.03
    distance_angstrom: Annotated[float, Field(gt=0, le=1)] = 0.1
    cutoff_angstrom: Annotated[float, Field(ge=2, le=12)] = 5.0


DEFAULT_TOLERANCES = MatchTolerances()


class Neighbours(Record):
    kind: str
    distances: tuple[float, ...]


class Environment(Record):
    kind: str
    neighbours: tuple[Neighbours, ...]


class StructuralFingerprint(Record):
    """Compare two with ``fingerprints_match``; ``digest`` only identifies this exact value."""

    composition_key: str
    volume_per_atom: float
    cutoff_angstrom: float
    environments: tuple[Environment, ...]

    @property
    def digest(self) -> str:
        encoded = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode()).hexdigest()


def composition(structure: Structure) -> dict[str, float]:
    """Atoms of each element in the cell, weighted by occupancy, in symbol order."""
    amounts: dict[str, list[float]] = defaultdict(list)
    for site in structure.sites:
        for item in site.species:
            amounts[element_of(item.symbol)].append(item.occupancy)
    return {symbol: math.fsum(amounts[symbol]) for symbol in sorted(amounts)}


def chemical_system(structure: Structure) -> str:
    """Sorted unique element symbols, for example ``C-O-Zn``."""
    return "-".join(composition(structure))


def composition_key(structure: Structure) -> str:
    """Atomic fractions to four decimals; the same for any supercell."""
    amounts = composition(structure)
    total = math.fsum(amounts.values())
    return "|".join(f"{symbol}:{amount / total:.4f}" for symbol, amount in amounts.items())


def reduced_formula(structure: Structure) -> str:
    """Smallest whole-number formula, symbols in alphabetical order (``Cl1Na1`` is ``ClNa``).

    A composition with no small whole-number ratio is written as atomic fractions instead.
    """
    amounts = composition(structure)
    smallest = min(amounts.values())
    ratios = {
        s: Ratio(a / smallest).limit_denominator(_MAX_DENOMINATOR) for s, a in amounts.items()
    }
    scale = math.lcm(*(ratio.denominator for ratio in ratios.values()))
    exact = all(abs(float(ratios[s]) - a / smallest) <= 1e-3 for s, a in amounts.items())
    if not exact or scale > _MAX_MULTIPLIER:
        total = math.fsum(amounts.values())
        return "".join(f"{s}{a / total:.4f}" for s, a in amounts.items())
    whole = {s: int(ratio * scale) for s, ratio in ratios.items()}
    divisor = math.gcd(*whole.values())
    return "".join(f"{s}{'' if n == divisor else n // divisor}" for s, n in whole.items())


def polymorph_group(structure: Structure) -> str:
    """The key shared by every structure of one composition, ordered or disordered."""
    return f"polymorph:{composition_key(structure)}"


def structural_fingerprint(
    structure: Structure, tolerances: MatchTolerances = DEFAULT_TOLERANCES
) -> StructuralFingerprint:
    """Per-site neighbour distances within the cutoff, split by what occupies the neighbour."""
    sites = structure.sites
    if len(sites) > MAX_FINGERPRINT_SITES:
        raise StructuresError(
            "fingerprint_too_large", f"more than {MAX_FINGERPRINT_SITES} sites in the cell"
        )
    kinds = []
    for site in sites:
        shares: dict[str, float] = defaultdict(float)
        for item in site.species:
            shares[element_of(item.symbol)] += item.occupancy
        kinds.append("+".join(f"{s}:{shares[s]:.2f}" for s in sorted(shares)))
    va, vb, vc = structure.lattice.vectors
    volume, cutoff = structure.lattice.volume, tolerances.cutoff_angstrom
    reach = []
    for first, second, periodic in zip(
        (vb, vc, va), (vc, va, vb), structure.periodicity, strict=True
    ):
        height = volume / math.hypot(
            first[1] * second[2] - first[2] * second[1],
            first[2] * second[0] - first[0] * second[2],
            first[0] * second[1] - first[1] * second[0],
        )
        reach.append(math.ceil(cutoff / height + 0.5) if periodic else 0)
    shifts = [
        (i, j, k)
        for i in range(-reach[0], reach[0] + 1)
        for j in range(-reach[1], reach[1] + 1)
        for k in range(-reach[2], reach[2] + 1)
    ]
    images = [tuple(i * va[n] + j * vb[n] + k * vc[n] for n in range(3)) for i, j, k in shifts]
    limit = cutoff * cutoff
    found: list[dict[str, list[float]]] = [defaultdict(list) for _ in sites]
    for m, site in enumerate(sites):
        for n in range(m, len(sites)):
            gap = [
                y - x - (round(y - x) if periodic else 0)
                for x, y, periodic in zip(
                    site.fractional_coordinates,
                    sites[n].fractional_coordinates,
                    structure.periodicity,
                    strict=True,
                )
            ]
            dx, dy, dz = (gap[0] * va[q] + gap[1] * vb[q] + gap[2] * vc[q] for q in range(3))
            for ix, iy, iz in images:
                square = (dx + ix) ** 2 + (dy + iy) ** 2 + (dz + iz) ** 2
                if square > limit or (m == n and square < 1e-12):
                    continue
                distance = round(math.sqrt(square), 6)
                found[m][kinds[n]].append(distance)
                if m != n:
                    found[n][kinds[m]].append(distance)
    environments = {
        Environment(
            kind=kinds[m],
            neighbours=tuple(
                Neighbours(kind=kind, distances=tuple(sorted(found[m][kind])))
                for kind in sorted(found[m])
            ),
        )
        for m in range(len(sites))
    }
    return StructuralFingerprint(
        composition_key=composition_key(structure),
        volume_per_atom=volume / math.fsum(site.occupied for site in sites),
        cutoff_angstrom=cutoff,
        environments=tuple(sorted(environments, key=lambda item: item.model_dump_json())),
    )


def _environments_match(first: Environment, second: Environment, tolerance: float, cutoff: float):
    if first.kind != second.kind:
        return False
    left = {item.kind: item.distances for item in first.neighbours}
    right = {item.kind: item.distances for item in second.neighbours}
    for kind in left.keys() | right.keys():
        a, b = left.get(kind, ()), right.get(kind, ())
        if any(abs(x - y) > tolerance for x, y in zip(a, b, strict=False)):
            return False
        # A neighbour near the cutoff may fall just outside it in the other structure.
        shared = min(len(a), len(b))
        if any(x < cutoff - tolerance for x in (*a[shared:], *b[shared:])):
            return False
    return True


def fingerprints_match(
    first: StructuralFingerprint,
    second: StructuralFingerprint,
    tolerances: MatchTolerances = DEFAULT_TOLERANCES,
) -> bool:
    if first.cutoff_angstrom != second.cutoff_angstrom:
        raise StructuresError("fingerprint_cutoff_mismatch", "the fingerprints use two cutoffs")
    if first.composition_key != second.composition_key:
        return False
    volumes = (first.volume_per_atom, second.volume_per_atom)
    if abs(volumes[0] - volumes[1]) > tolerances.volume_per_atom_relative * max(volumes):
        return False
    pairs = ((first.environments, second.environments), (second.environments, first.environments))
    return all(
        any(
            _environments_match(one, other, tolerances.distance_angstrom, first.cutoff_angstrom)
            for other in others
        )
        for ones, others in pairs
        for one in ones
    )


def is_duplicate(
    first: Structure, second: Structure, tolerances: MatchTolerances = DEFAULT_TOLERANCES
) -> bool:
    if composition_key(first) != composition_key(second):
        return False
    return fingerprints_match(
        structural_fingerprint(first, tolerances),
        structural_fingerprint(second, tolerances),
        tolerances,
    )


def group_polymorphs(
    structures: Sequence[Structure], tolerances: MatchTolerances = DEFAULT_TOLERANCES
) -> dict[str, list[list[str]]]:
    """Polymorph-group key to clusters of duplicate structure ids.

    Each cluster is one distinct polymorph. A structure joins every cluster it matches and
    merges them, so the result does not depend on input order.
    """
    ids = [item.structure_id for item in structures]
    if len(set(ids)) != len(ids):
        raise StructuresError("structure_id_repeated", "structure ids must be unique")
    groups: dict[str, list[list[tuple[str, StructuralFingerprint]]]] = defaultdict(list)
    for structure in structures:
        fingerprint = structural_fingerprint(structure, tolerances)
        clusters = groups[polymorph_group(structure)]
        matched = [
            cluster
            for cluster in clusters
            if any(fingerprints_match(fingerprint, other, tolerances) for _, other in cluster)
        ]
        merged = [(structure.structure_id, fingerprint)]
        for cluster in matched:
            merged += cluster
        kept = [c for c in clusters if not any(c is cluster for cluster in matched)]
        groups[polymorph_group(structure)] = [*kept, merged]
    return {
        key: sorted(sorted(name for name, _ in cluster) for cluster in groups[key])
        for key in sorted(groups)
    }
