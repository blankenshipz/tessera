"""Read-only surfaces over the evidence of the Tessera Materials packages.

``SURFACES`` is the one list of them: ``api`` serves each as a route, ``mcp_tools`` as a tool
and ``cli`` as a verb. Nothing here writes state, runs a calculation or decides anything.
"""

from __future__ import annotations

from dataclasses import dataclass

__version__ = "0.1.0"

PREFIX = "/materials/surfaces"
READ_SCOPE = "data:read"
DISABLED_CODE = "materials_module_disabled"


@dataclass(frozen=True)
class Surface:
    """One read: its route is ``PREFIX/name`` and its CLI verb is ``name``."""

    name: str
    help: str

    @property
    def path(self) -> str:
        return f"{PREFIX}/{self.name}"

    @property
    def tool(self) -> str:
        return "tessera_materials_" + self.name.replace("-", "_")


SURFACES = (
    Surface(
        "structures",
        "crystal and disordered structures, disorder groups, ordered-approximation parents, "
        "and polymorph and duplicate groups",
    ),
    Surface(
        "hull-claims",
        "hull, stability and novelty claims with method, reference set, corrections and "
        "uncertainty",
    ),
    Surface(
        "hazard-screens",
        "hazard and restricted-substance screens, and whether each passes the gate now",
    ),
    Surface(
        "holdout-splits",
        "whether each holdout split is disjoint by chemical system, polymorph group and "
        "parent framework",
    ),
    Surface(
        "cascade-runs",
        "gas-adsorption cascade levels, their risks, and promotion decisions checked against "
        "the locked rule",
    ),
    Surface(
        "lab-reconciliations",
        "synthesis batch item states, XRD interpretations and phase-bound property assays",
    ),
    Surface("plugins", "installed Materials packages, their versions and load errors"),
)

__all__ = ["DISABLED_CODE", "PREFIX", "READ_SCOPE", "SURFACES", "Surface"]
