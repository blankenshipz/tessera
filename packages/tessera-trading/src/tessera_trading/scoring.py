"""Scoring vocabulary for the Research-base harness (ADR 0201).

The cost, the kill threshold, the evidence class and the annualisation of a gate score are not
defaults here: they are the ``scoring`` terms of the instance's locked plan, and the core score
route refuses any other value. This module re-exports the generic pieces a Trading caller needs.
It ships no model, no real experiment and no vendor wiring.
"""

from tessera_control.scoring_harness import CostModel, kill_nonpositive_net_sharpe

__all__ = ["CostModel", "kill_nonpositive_net_sharpe"]
