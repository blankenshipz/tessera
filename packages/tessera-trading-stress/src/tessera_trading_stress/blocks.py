"""Seeded joint block resampling of a return tape.

Runs of consecutive sessions are drawn with replacement and laid end to end. A session's whole
cross-section always moves together, so co-movement between names survives, and so does whatever
persists within a block. Names are never resampled on their own.

The result is played on the first ``length`` sessions of the original calendar, and each row keeps
the session it came from. Block starts are uniform over the starts that fit, so the first and last
few sessions of the history are drawn a little less often than the rest.

Only returns can be resampled: price levels from different blocks do not join, and every seam would
be a false jump. Use ``returns_from_prices`` first and ``prices_from_returns`` afterwards.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Any

from ._common import StressRefused, check_seed, whole
from .record import RESAMPLED, digest
from .tape import RETURNS, Tape, TapeRow

DEFAULT_BLOCK_SESSIONS = 15  # about three weeks
MIN_BLOCK_SESSIONS = 10  # a multi-week block is at least two weeks
MAX_BLOCK_SESSIONS = 65  # about a quarter


@dataclass(frozen=True)
class Resample:
    """A resampled tape and the draws that made it."""

    tape: Tape
    seed: int
    block_sessions: int
    #: First source session of each block, in the order drawn. The last block may be cut short.
    block_starts: tuple[str, ...]
    source_digest: str

    @property
    def label(self) -> str:
        return RESAMPLED

    def as_dict(self) -> dict[str, Any]:
        """The draws, without the rows (see ``tape.as_dict()``)."""
        return {
            "label": self.label,
            "gate_verdict": False,
            "seed": self.seed,
            "block_sessions": self.block_sessions,
            "block_starts": list(self.block_starts),
            "length": len(self.tape.rows),
            "source_digest": self.source_digest,
            "tape_digest": digest(self.tape.as_dict()),
        }


def resample_blocks(
    tape: Tape,
    *,
    seed: int,
    length: int | None = None,
    block_sessions: int = DEFAULT_BLOCK_SESSIONS,
) -> Resample:
    """``length`` sessions (by default as many as ``tape`` has) of joint blocks."""
    check_seed(seed)
    whole(block_sessions, "block_sessions", low=MIN_BLOCK_SESSIONS, high=MAX_BLOCK_SESSIONS)
    if tape.kind != RETURNS:
        raise StressRefused("prices_not_resampled", "convert prices to returns before resampling")
    if tape.origin == RESAMPLED:
        raise StressRefused("already_resampled", "resample the original history instead")
    if tape.origin != "input":
        raise StressRefused("tape_not_input", "resampling would relabel a faulted tape")
    if any(row.as_of != row.session for row in tape.rows):
        raise StressRefused("tape_stale", "resampling would make stale rows look current")
    count = len(tape.rows)
    if block_sessions > count:
        raise StressRefused("tape_too_short", f"{count} sessions cannot fill one block")
    size = count if length is None else whole(length, "length", low=1)
    if size > count:
        raise StressRefused("length_too_long", f"the calendar has only {count} sessions to use")
    rng = random.Random(seed)
    starts = [rng.randrange(count - block_sessions + 1) for _ in range(-(-size // block_sessions))]
    picked = [tape.rows[start + step] for start in starts for step in range(block_sessions)]
    rows = tuple(
        TapeRow(day, source.values, source_session=source.session)
        for day, source in zip(tape.sessions[:size], picked, strict=False)
    )
    return Resample(
        tape=Tape(rows, RETURNS, RESAMPLED),
        seed=seed,
        block_sessions=block_sessions,
        block_starts=tuple(tape.sessions[start] for start in starts),
        source_digest=digest(tape.as_dict()),
    )
