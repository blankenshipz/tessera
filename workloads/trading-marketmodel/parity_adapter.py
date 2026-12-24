"""The market model as the parity harness's ``ForecastPaths``, one adapter per head.

``train_path`` runs the whole chunk through ``forward`` in one batch. ``serve_path`` runs one day
through ``step`` and carries only the past in its state. Both read rows through the library's
alignment, which sorts sessions and stocks, so the order rows arrive in changes nothing.

Weights are frozen: neither path trains. To check the model after training steps, train first and
pass the result to :func:`adapter_factory`.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import torch
from model import History, MarketModelTransformer, batch_tensors, seeded_model
from tessera_trading_marketmodel import (
    HORIZONS,
    MarketModelRefused,
    TokenBatch,
    admit_panel,
    align_day,
    align_tokens,
    check_batch,
)
from tessera_trading_parity.harness import Chunk, ServingDay


class MarketModelPaths:
    """Both forecast paths of one head."""

    def __init__(self, model: MarketModelTransformer, horizon: int) -> None:
        if horizon not in HORIZONS:
            raise MarketModelRefused("horizon_unsupported", f"{horizon!r} has no head")
        self.model = model.eval()
        self.horizon = horizon

    def train_path(self, chunk: Chunk) -> dict[str, dict[str, float]]:
        batch = align_tokens(
            chunk.rows(),
            chunk.sessions,
            as_of=chunk.panel.as_of,
            calendar=chunk.panel.sessions,
            admission=admit_panel(chunk.panel, purpose="evaluation"),
        )
        return forecast_batch(self.model, batch)[self.horizon]

    def initial_state(self) -> History:
        return self.model.empty_history()

    def serve_path(self, state: Any, session: ServingDay) -> tuple[dict[str, float], History]:
        day = align_day(session.session, session.rows)
        found, after = forecast_day(self.model, day, state)
        return found[self.horizon], after


def forecast_batch(
    model: MarketModelTransformer, batch: TokenBatch
) -> dict[int, dict[str, dict[str, float]]]:
    """``{horizon: {session: {entity: score}}}`` from one pass over the whole batch, which must
    carry a synthetic admission."""
    check_batch(batch)
    if not batch.entities:
        return {h: {session: {} for session in batch.sessions} for h in HORIZONS}
    with torch.inference_mode():
        scores = {h: s.tolist() for h, s in model(*batch_tensors(batch)).items()}
    return {
        horizon: {
            session: {
                entity: score
                for entity, score, present in zip(
                    batch.entities, grid[row], batch.mask[row], strict=True
                )
                if present
            }
            for row, session in enumerate(batch.sessions)
        }
        for horizon, grid in scores.items()
    }


def forecast_day(
    model: MarketModelTransformer, day: TokenBatch, history: History
) -> tuple[dict[int, dict[str, float]], History]:
    """``{horizon: {entity: score}}`` for one session, and the history for the next.

    The parity harness serves rows without their panel, so there is no admission to ask for here;
    a day with any stock must instead be labelled synthetic."""
    if day.entities and day.data_label != "synthetic":
        raise MarketModelRefused("data_label_mixed", "the served day is not labelled synthetic")
    values, mask = batch_tensors(day)
    present = tuple(e for e, here in zip(day.entities, day.mask[0], strict=True) if here)
    with torch.inference_mode():
        scores, after = model.step(day.sessions[0], present, values[0][mask[0]], history)
    return {
        horizon: dict(zip(present, found.tolist(), strict=True))
        for horizon, found in scores.items()
    }, after


def adapter_factory(model: MarketModelTransformer, horizon: int) -> Callable[[], MarketModelPaths]:
    """A factory that gives a new model with ``model``'s present weights each time, so that no
    run can reach what another stored on it."""
    spec = model.spec
    weights = {name: value.detach().clone() for name, value in model.state_dict().items()}

    def build() -> MarketModelPaths:
        fresh = seeded_model(spec, 0)
        fresh.load_state_dict(weights)
        return MarketModelPaths(fresh, horizon)

    return build
