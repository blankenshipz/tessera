"""Trading vocabulary for the Research-base scoring harness (ADR 0201).

The published convention is a 10 bps one-way turn cost and a kill rule of
net Sharpe at that cost <= 0, applied to the LightGBM baseline walk-forward
(and to any later candidate scored the same way). This package still does
not ship a model, a real experiment, or vendor wiring.
"""

from tessera_control.scoring_harness import (
    TRADING_BASELINE_COST,
    TRADING_KILL_NET_SHARPE,
    TRADING_TURN_COST_BPS,
    CostModel,
    kill_nonpositive_net_sharpe,
)

BASELINE_TURN_COST_BPS = TRADING_TURN_COST_BPS
BASELINE_KILL_NET_SHARPE = TRADING_KILL_NET_SHARPE
BASELINE_COST: CostModel = TRADING_BASELINE_COST
kill_baseline = kill_nonpositive_net_sharpe

__all__ = [
    "BASELINE_COST",
    "BASELINE_KILL_NET_SHARPE",
    "BASELINE_TURN_COST_BPS",
    "kill_baseline",
]
