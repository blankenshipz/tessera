"""The tape and the record of a resampled replay, without the optional stress package.

A replay with the caller's own ``resample_blocks`` must run where ``tessera-trading-stress`` is not
installed. This is the part of that package such a replay needs: the same names, checks, refusal
codes and bytes. The tests hold the two together. Standard library only.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date
from types import MappingProxyType
from typing import Any

from .spec import SEALED_WINDOW_START

RETURNS = "returns"
PRICES = "prices"
SYNTHETIC = "synthetic"
RESAMPLED = "resampled"
ORIGINS = ("input", RESAMPLED, SYNTHETIC)
DEFAULT_BLOCK_SESSIONS = 15
RECORD_FORMAT = "tessera-trading-stress-record-v1"


class StressRefused(ValueError):
    """An input that must not be used, with a stable ``code``."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


# -- the tape ------------------------------------------------------------------------------


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise StressRefused("number_invalid", f"{name} must be a number")
    try:
        found = float(value)
    except OverflowError:
        found = math.inf
    if not math.isfinite(found):
        raise StressRefused("number_invalid", f"{name} must be finite")
    return found


def _session(value: Any, name: str = "session") -> str:
    try:
        valid = isinstance(value, str) and date.fromisoformat(value).isoformat() == value
    except ValueError:
        valid = False
    if not valid:
        raise StressRefused("date_invalid", f"{name} must be a YYYY-MM-DD date")
    if value >= SEALED_WINDOW_START:
        raise StressRefused(
            "holdout_sealed",
            f"{name} {value} is in the sealed holdout, from {SEALED_WINDOW_START} on",
        )
    return value


@dataclass(frozen=True)
class TapeRow:
    """One session's values, None where a name has none, and the session they were taken from."""

    session: str
    values: Mapping[str, float | None]
    as_of: str = ""  # defaults to ``session``
    source_session: str = ""  # defaults to ``session``

    def __post_init__(self) -> None:
        _session(self.session)
        for name in ("as_of", "source_session"):
            object.__setattr__(self, name, _session(getattr(self, name) or self.session, name))
        if self.as_of > self.session:
            raise StressRefused("tape_invalid", f"{self.session}: as_of is later than the session")
        if not isinstance(self.values, Mapping):
            raise StressRefused("tape_invalid", f"{self.session}: values must be an object")
        if not all(isinstance(name, str) and name for name in self.values):
            raise StressRefused(
                "text_invalid", f"{self.session}: a name must be a non-empty string"
            )
        checked = {
            name: None
            if self.values[name] is None
            else _number(self.values[name], f"{self.session} {name}")
            for name in sorted(self.values)
        }
        object.__setattr__(self, "values", MappingProxyType(checked))


@dataclass(frozen=True)
class Tape:
    rows: tuple[TapeRow, ...]
    kind: str = RETURNS
    origin: str = "input"

    def __post_init__(self) -> None:
        object.__setattr__(self, "rows", tuple(self.rows))
        if not self.rows:
            raise StressRefused("tape_empty", "a tape needs at least one session")
        if self.kind not in (RETURNS, PRICES):
            raise StressRefused("tape_invalid", "kind must be returns or prices")
        if self.origin not in ORIGINS:
            raise StressRefused("tape_invalid", f"origin must be one of {list(ORIGINS)}")
        for before, after in zip(self.rows, self.rows[1:], strict=False):
            if after.session <= before.session:
                raise StressRefused(
                    "tape_dates_not_increasing", f"{after.session} follows {before.session}"
                )
        for row in self.rows:
            for name, value in row.values.items():
                if value is None:
                    continue
                if self.kind == PRICES and value <= 0.0:
                    raise StressRefused("tape_invalid", f"{row.session} {name}: price not above 0")
                if self.kind == RETURNS and value < -1.0:
                    raise StressRefused("tape_invalid", f"{row.session} {name}: return below -1")

    @property
    def sessions(self) -> tuple[str, ...]:
        return tuple(row.session for row in self.rows)

    @property
    def label(self) -> str:
        return RESAMPLED if self.origin == RESAMPLED else SYNTHETIC

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "origin": self.origin,
            "label": self.label,
            "rows": [
                {
                    "session": row.session,
                    "as_of": row.as_of,
                    "source_session": row.source_session,
                    "values": dict(row.values),
                }
                for row in self.rows
            ],
        }


def make_tape(
    days: Iterable[tuple[str, Mapping[str, float | None]]], *, kind: str = RETURNS
) -> Tape:
    return Tape(tuple(TapeRow(day, values) for day, values in days), kind)


def returns_from_prices(tape: Tape) -> Tape:
    """Returns against each name's last known price; the first session is dropped."""
    if tape.kind != PRICES:
        raise StressRefused("tape_kind", "this needs a price tape")
    if len(tape.rows) < 2:
        raise StressRefused("tape_too_short", "returns need at least two sessions")
    last: dict[str, float] = {}
    rows = []
    for row in tape.rows:
        moves = {
            name: None if price is None or name not in last else price / last[name] - 1.0
            for name, price in row.values.items()
        }
        last.update({name: price for name, price in row.values.items() if price is not None})
        rows.append(replace(row, values=moves))
    return Tape(tuple(rows[1:]), RETURNS, tape.origin)


def prices_from_returns(tape: Tape, *, base: float) -> Tape:
    """Price levels that start from ``base``. No price on a day without a return."""
    if tape.kind != RETURNS:
        raise StressRefused("tape_kind", "this needs a return tape")
    levels: dict[str, float] = {}
    rows = []
    for row in tape.rows:
        for name, move in row.values.items():
            if move is not None:
                levels[name] = levels.get(name, base) * (1.0 + move)
        prices = {name: None if v is None else levels[name] for name, v in row.values.items()}
        rows.append(replace(row, values=prices))
    return Tape(tuple(rows), PRICES, tape.origin)


# -- the record ----------------------------------------------------------------------------


def _json(value: Any) -> Any:
    """JSON types only. Tuples become lists and ``-0.0`` becomes ``0.0``."""
    if isinstance(value, Mapping):
        if not all(isinstance(key, str) for key in value):
            raise StressRefused("not_canonical", "object keys must be strings")
        return {key: _json(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_json(item) for item in value]
    if isinstance(value, float):
        if not math.isfinite(value):
            raise StressRefused("not_canonical", "a number is not finite")
        return value + 0.0
    if value is None or isinstance(value, str | int):
        return value
    raise StressRefused("not_canonical", f"not serializable: {type(value).__name__}")


def canonical_bytes(value: Any) -> bytes:
    return json.dumps(_json(value), sort_keys=True, separators=(",", ":"), allow_nan=False).encode(
        "ascii"
    )


def digest(value: Any) -> str:
    """SHA-256 of the canonical JSON."""
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def _refuse_verdicts(value: Any) -> None:
    if isinstance(value, Mapping):
        if value.get("gate_verdict", False) is not False:
            raise StressRefused("gate_verdict_refused", "a stress record is never a gate verdict")
        for item in value.values():
            _refuse_verdicts(item)
    elif isinstance(value, list | tuple):
        for item in value:
            _refuse_verdicts(item)


def make_record(kind: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """The record of ``payload`` labelled ``resampled``, as the stress package makes it."""
    _refuse_verdicts(payload)
    body = {
        "format": RECORD_FORMAT,
        "kind": kind,
        "label": RESAMPLED,
        "gate_verdict": False,
        "payload": _json(payload),
    }
    return {**body, "record_digest": digest(body)}
