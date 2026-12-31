"""The scopes of a standard hosted-agent credential, and what a profile's tools need.

``scripts/enroll_local_mcp.py --hosted-agent`` grants ``STANDARD_SCOPES`` to a *new* credential;
nothing here changes an issued one, and no other enrollment uses the set. The lists are written
out, not computed from the registry, so that a new tool never widens an enrollment by itself: a
test compares ``READ_SCOPES`` with the platform manifest and fails until a person decides.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

# Every scope that a served, loop-callable tool with permission ``read`` needs, except
# ``campaign:submit`` (the spec check and the wave dry run) and ``loop:pause`` (memory reads and
# context search), which are not read scopes and are in ``HOST_SCOPES``.
READ_SCOPES = (
    "artifact:read",
    "budget:read",
    "campaign:logs",
    "campaign:read",
    "context:read",
    "data:read",
    "experiments:read",
    "notebook:read",
    "proposal:read",
    "results:read",
    "review:read",
    "snapshot:read",
)
# What the host does beyond reading: submit and cancel its own campaigns (a person or a
# delegation still approves them), propose research, report for its agents (``loop:pause``) and
# account for its own model calls.
HOST_SCOPES = (
    "campaign:cancel",
    "campaign:submit",
    "loop:pause",
    "model_spend:read",
    "model_spend:record",
    "proposal:create",
)
STANDARD_SCOPES = tuple(sorted((*READ_SCOPES, *HOST_SCOPES)))

# Scopes that a route checks beside its tool's own.
_ALSO_NEEDED = {
    "tessera_data_fold_cuts": ("experiments:read",),
    "tessera_data_plan_fold_cuts": ("experiments:read",),
    "tessera_request_authority": ("authority:consume",),
}


def missing_scopes(registry: Any, tools: Iterable[str], held: Iterable[str]) -> dict[str, int]:
    """The scopes that ``tools`` need and ``held`` lacks, each with how many tools need it."""
    missing: dict[str, int] = {}
    held = frozenset(held)
    for name in sorted(set(tools)):
        scope = registry.spec(name).entry.mcp_scope
        needed = {*_ALSO_NEEDED.get(name, ()), *(() if scope is None else (scope,))}
        for lacking in needed - held:
            missing[lacking] = missing.get(lacking, 0) + 1
    return dict(sorted(missing.items()))
