"""A small model whose parity is known, to show that the harness can pass and can fail.

A name's raw score is a fixed linear combination of its tokens. Its forecast is that score less
the mean of the name's own scores up to and including the session. Sums use ``math.fsum``, which
is exactly rounded, so the batch and the day-by-day forms agree to the last bit.

The failing variant makes a common mistake: its training path takes that mean over the whole
chunk, later sessions included, which no serving path can reproduce.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .harness import Chunk, ServingDay

WEIGHTS = {
    "rank_total_return": -0.5,
    "rank_volume_ratio": 0.3,
    "rank_range": -0.2,
    "total_return": 1.0,
}
State = Mapping[str, tuple[float, ...]]  # each name's raw scores so far


def raw_scores(rows: Iterable[Mapping[str, Any]]) -> dict[str, float]:
    """``{entity: score}``; a name that lacks one of the tokens is not scored."""
    return {
        row["entity"]: math.fsum(weight * row[name] for name, weight in WEIGHTS.items())
        for row in rows
        if all(name in row for name in WEIGHTS)
    }


def _mean(values: Sequence[float]) -> float:
    return math.fsum(values) / len(values)


@dataclass(frozen=True)
class ReferenceModel:
    use_full_history_stats: bool = False

    def train_path(self, chunk: Chunk) -> dict[str, dict[str, float]]:
        raw = {session: raw_scores(rows) for session, rows in chunk.rows().items()}
        history: dict[str, list[float]] = {}
        position: dict[tuple[str, str], int] = {}
        for session in chunk.sessions:
            for entity, score in raw[session].items():
                scores = history.setdefault(entity, [])
                scores.append(score)
                position[session, entity] = len(scores)

        def seen(session: str, entity: str) -> list[float]:
            scores = history[entity]
            if self.use_full_history_stats:
                return scores  # the planted leak
            return scores[: position[session, entity]]

        return {
            session: {
                entity: score - _mean(seen(session, entity))
                for entity, score in raw[session].items()
            }
            for session in chunk.sessions
        }

    def initial_state(self) -> State:
        return {}

    def serve_path(self, state: State, session: ServingDay) -> tuple[dict[str, float], State]:
        today = raw_scores(session.rows)
        seen = {entity: (*state.get(entity, ()), score) for entity, score in today.items()}
        forecast = {entity: score - _mean(seen[entity]) for entity, score in today.items()}
        return forecast, {**state, **seen}


def reference_model() -> ReferenceModel:
    """The causal variant: both paths agree exactly."""
    return ReferenceModel()


def failing_reference_model() -> ReferenceModel:
    """The variant whose training path uses later sessions."""
    return ReferenceModel(use_full_history_stats=True)
