"""Execution modes. Everything this package can do is simulated.

``PAPER`` and ``SHADOW_LIVE`` run the same arithmetic. ``SHADOW_LIVE`` only labels a run whose
bars the caller took from a current market feed; the caller supplies them, this package fetches
nothing. ``LIVE`` exists so that asking for it gets a coded answer.

There is no order-sending interface to implement. :class:`LiveGate` records that a future plugin
was switched on and named, but holds no callable, so no setting here can make an order leave the
process: with both set the answer is still a refusal.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from ._common import ExecutionRefused, text

UNKNOWN_MODE = "execution_mode_unknown"
# The tournament's code for the same refusal.
LIVE_NOT_AVAILABLE = "live_mode_not_available"
LIVE_PLUGIN_NOT_REGISTERED = "live_plugin_not_registered"
LIVE_NOT_IMPLEMENTED = "live_execution_not_implemented"


class ExecutionMode(StrEnum):
    PAPER = "paper"
    SHADOW_LIVE = "shadow_live"
    LIVE = "live"


@dataclass(frozen=True)
class LiveGate:
    """Off by default. ``registered_plugin`` is only a name."""

    live_plugin_enabled: bool = False
    registered_plugin: str | None = None

    def __post_init__(self) -> None:
        if self.registered_plugin is not None:
            text(self.registered_plugin, "registered_plugin")


def require_simulated_mode(mode: Any, gate: LiveGate | None = None) -> ExecutionMode:
    """``mode`` if it is simulated, else a refusal. ``LIVE`` is never returned."""
    gate = gate or LiveGate()
    try:
        found = ExecutionMode(mode)
    except ValueError:
        raise ExecutionRefused(
            UNKNOWN_MODE, "the mode must be paper or shadow_live", requires_escalation=True
        ) from None
    if found is not ExecutionMode.LIVE:
        return found
    if gate.live_plugin_enabled is not True:
        code, detail = LIVE_NOT_AVAILABLE, "live execution is disabled; use paper or shadow_live"
    elif gate.registered_plugin is None:
        code, detail = LIVE_PLUGIN_NOT_REGISTERED, "no live broker plugin is registered"
    else:
        code, detail = LIVE_NOT_IMPLEMENTED, "this package has no path that sends an order"
    raise ExecutionRefused(code, detail, requires_escalation=True)
