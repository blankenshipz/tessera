# tessera-materials-structures

Typed records for crystal and disordered structures. Pure Python with one dependency,
pydantic. It runs no simulation and does not decide whether a structure is stable.

```
pip install ./packages/tessera-materials-structures
```

```python
from tessera_materials_structures import chemical_system, import_cif

record = import_cif(open("example.cif", "rb").read(), source="example database")
record.structure.is_disordered
record.original_sha256
chemical_system(record.structure)
```

## What it does

* **Schema** (`Structure`): one full unit cell with stated units, partial occupancies,
  explicit vacancies, disorder groups, periodicity, and optional charge and spin. Occupancies
  on a site never sum above one. An ordered approximation must name its parent and its
  enumeration method; `check_derivation(child, parent)` refuses one that hides it.
* **CIF import** (`import_cif`): keeps the original bytes and their sha256. Atom rows are
  expanded with the file's symmetry operations. A file that claims a space group other than
  P1 without listing operations is refused, unless the caller passes
  `sites_are_full_cell=True`.
* **Symmetry**: the lattice system of the cell as given is recomputed, with its tolerances and
  tool version. The file's space group is stored as an unverified claim. This package does not
  determine space groups, so `computed_space_group` stays empty unless another tool fills it.
* **Grouping**: chemical system, reduced formula, composition key, polymorph group, and
  duplicate detection that does not depend on origin, axes or supercell. Mirror images are
  not told apart.
* **Claims**: `StabilityClaim` cannot exist without energy above hull, method, reference
  phases, reference-set version, corrections and uncertainty. Energies from two methods share
  a hull only with a declared correction. `NoveltyClaim` is always relative to a dated
  reference set.

Refusals carry a stable `code`. Pydantic validation errors use the same codes as error types.

## Limits

CIF text must be UTF-8 with one data block. Occupancies are read as written: three species at
`0.3333` leave a computed vacancy of `0.0001`, and three at `0.3334` are refused.
Fingerprints are limited to 1,000 sites per cell.
