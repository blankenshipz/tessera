"""Read-only surfaces over robotics evidence.

``SURFACES`` is the one list of them: ``api`` serves each as a GET route, ``mcp_tools`` as a tool
and ``cli`` as a verb. Nothing here writes state, imports a robot SDK or sends a command. Every
surface refuses with ``robotics_module_disabled`` until the owner enables the module (ADR 0192).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from tessera_robotics import MODULE_ID

PREFIX = "/robotics/surfaces"
READ_SCOPE = "data:read"
DISABLED_ERROR_CODE = "robotics_module_disabled"
DISABLED_DETAIL = "the robotics module is not enabled on this instance"

EnabledFn = Callable[[], bool]


@dataclass(frozen=True)
class Surface:
    """One read: its route is ``PREFIX/name`` and its CLI verb is ``name``."""

    name: str
    help: str
    # Query parameters, each with whether it is required.
    query: tuple[tuple[str, bool], ...] = ()

    @property
    def path(self) -> str:
        return f"{PREFIX}/{self.name}"

    @property
    def tool(self) -> str:
        return "tessera_robotics_" + self.name.replace("-", "_")


SURFACES = (
    Surface(
        "module-status",
        "robotics module manifest, metric vocabulary, package checks and enabled state",
    ),
    Surface(
        "episode-review",
        "episode manifests with their timestamp sync report and split group keys",
        (("episode_id", False), ("task_id", False)),
    ),
    Surface(
        "eval-summary",
        "outcome, latency and recovery metrics per policy and level, with intervention and"
        " safety-stop totals",
        (("policy_digest", False), ("level", False)),
    ),
    Surface(
        "paired-comparisons",
        "paired interleaved A/B comparisons with clustered intervals",
        (("protocol_id", False),),
    ),
    Surface(
        "rl-campaigns",
        "experience campaign rounds, label lineage and practice-session import audits",
        (("campaign_id", False),),
    ),
    Surface(
        "safety-incidents",
        "chronological log of human interventions and safety stops",
        (("site_id", False), ("cell_id", False)),
    ),
)


class RoboticsSurfaceRefused(ValueError):  # noqa: N818 - condition name, as in the peer packages
    """A coded refusal. ``str()`` is ``code: detail``."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def robotics_enabled(predicate: EnabledFn | None = None) -> bool:
    """Whether the owner enabled the robotics module on this instance.

    ``tessera_control`` answers. If it cannot, the module is not enabled, so installing
    this package never enables anything. ``predicate`` replaces that answer in tests and
    standalone use; one that raises also counts as not enabled.
    """
    try:
        if predicate is not None:
            return bool(predicate())
        try:
            # Preferred: it also knows the control API's answer inside a separate MCP process.
            from tessera_control.research_modules import module_enabled
        except ImportError:  # a core without that answer: only its registry can say
            from tessera_control.research_modules import module_ids

            return MODULE_ID in module_ids()
        return bool(module_enabled(MODULE_ID))
    except Exception:  # noqa: BLE001 - an unanswerable question means not enabled
        return False


def require_enabled(enabled_fn: EnabledFn | None = None) -> None:
    if not robotics_enabled(enabled_fn):
        raise RoboticsSurfaceRefused(DISABLED_ERROR_CODE, DISABLED_DETAIL)


__all__ = [
    "DISABLED_DETAIL",
    "DISABLED_ERROR_CODE",
    "PREFIX",
    "READ_SCOPE",
    "SURFACES",
    "EnabledFn",
    "RoboticsSurfaceRefused",
    "Surface",
    "require_enabled",
    "robotics_enabled",
]
