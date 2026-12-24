"""The required pre-registration of both studies, fixed before any run.

R3 is the timing scorecard, R4 the persistence-aware objective. No field has a default: a missing
one is refused by name. Something optional is still a required field, whose ``null`` states that
it was not declared:

* ``capture_ratio_proxy`` and ``response_latency_proxy``: null keeps that metric
  ``synthetic_only``;
* ``change_penalty``: null means the change-penalty variant does not run.

``Prereg`` validates however it is built. Its digest is the SHA-256 of its canonical JSON, in which
every real-valued field is a float, so ``1`` and ``1.0`` in an input file pin the same digest. A
digest shows that the content did not change. That it was recorded before the run is only as sure
as the place the caller recorded it.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

from tessera_trading_panel import PanelRefused, Shift, SynthSpec
from tessera_trading_panel.synth import ARMS

PREREG_FORMAT = "tessera-trading-diagnostics-prereg-v1"
EVIDENCE = "synthetic"  # the only evidence these studies produce; a file must say so

# Panel settings that are not part of the grid. Fixed here, and always passed, so that a changed
# panel default cannot move a pinned run.
PANEL_REDUCIBLE_SHARE = 0.5
PANEL_LOG_VOL_SD = 0.5
PANEL_START = "2024-01-02"  # labels the synthetic calendar
PANEL_REPLAY_POLICY = "provisional_all"


class DiagnosticsRefused(ValueError):  # noqa: N818 - condition name, as in the peer packages
    """A coded refusal. ``str()`` is ``code: detail``."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def _invalid(detail: str) -> DiagnosticsRefused:
    return DiagnosticsRefused("prereg_invalid", detail)


def canonical_bytes(value: Any) -> bytes:
    """Sorted keys, compact separators, ASCII, no NaN or infinity."""
    try:
        text = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError) as error:
        raise DiagnosticsRefused("not_canonical_json", str(error)) from None
    return text.encode("ascii")


def parse_json(text: str | bytes) -> Any:
    """JSON without NaN, infinities or repeated keys."""

    def constant(token: str) -> Any:
        raise _invalid(f"{token} is not a number")

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        found: dict[str, Any] = {}
        for key, value in pairs:
            if key in found:
                raise _invalid(f"an object repeats the key {key!r}")
            found[key] = value
        return found

    try:
        return json.loads(text, parse_constant=constant, object_pairs_hook=unique)
    except DiagnosticsRefused:
        raise
    except (ValueError, RecursionError) as error:
        raise _invalid(f"not JSON: {error}") from None


def _check_keys(value: Any, where: str, required: tuple[str, ...]) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise _invalid(f"{where} must be an object")
    unknown = sorted(str(key) for key in value if key not in required)
    if unknown:
        raise DiagnosticsRefused("prereg_field_unknown", f"{where}: {', '.join(unknown)}")
    missing = [key for key in required if key not in value]
    if missing:
        raise DiagnosticsRefused("prereg_field_missing", f"{where}: {', '.join(missing)}")
    return value


def _integer(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _invalid(f"{name} must be a whole number")
    return value


def _count(value: Any, name: str) -> int:
    if _integer(value, name) < 1:
        raise _invalid(f"{name} must be at least 1")
    return value


def _lead(value: Any, name: str) -> int:
    if _integer(value, name) < 0:
        raise _invalid(f"{name} must be at least 0")
    return value


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise _invalid(f"{name} must be a number")
    try:
        number = float(value)
    except OverflowError:
        number = math.inf
    if not math.isfinite(number):
        raise _invalid(f"{name} must be finite")
    return number + 0.0  # -0.0 becomes 0.0, so both pin the same digest


def _real(accepts: Callable[[float], bool], bounds: str) -> Callable[[Any, str], float]:
    def check(value: Any, name: str) -> float:
        number = _number(value, name)
        if not accepts(number):
            raise _invalid(f"{name} must be {bounds}")
        return number

    return check


_above_zero = _real(lambda x: x > 0, "greater than 0")
_share = _real(lambda x: 0 < x <= 1, "in (0, 1]")
_inside_unit = _real(lambda x: 0 < x < 1, "strictly between 0 and 1")


def _increasing(item: Callable[[Any, str], Any]) -> Callable[[Any, str], tuple[Any, ...]]:
    """A non-empty, strictly increasing list. One order per grid means one digest per grid."""

    def check(value: Any, name: str) -> tuple[Any, ...]:
        if not isinstance(value, list | tuple) or not value:
            raise _invalid(f"{name} must be a non-empty list")
        found = tuple(item(entry, f"{name}[{index}]") for index, entry in enumerate(value))
        if any(a >= b for a, b in zip(found, found[1:], strict=False)):
            raise _invalid(f"{name} must be strictly increasing")
        return found

    return check


def _text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise _invalid(f"{name} must be non-empty text with no space around it")
    return value


@dataclass(frozen=True)
class Proxy:
    """What stands in for a planted quantity where nothing is planted."""

    name: str
    definition: str

    def __post_init__(self) -> None:
        _text(self.name, "a proxy's name")
        _text(self.definition, "a proxy's definition")


@dataclass(frozen=True)
class ChangePenalty:
    """The alternative objective: a penalty on the day-to-day change of the score."""

    name: str
    strength: float

    def __post_init__(self) -> None:
        _text(self.name, "the change penalty's name")
        object.__setattr__(
            self, "strength", _above_zero(self.strength, "the change penalty's strength")
        )


def _nullable(kind: type) -> Callable[[Any, str], Any]:
    names = tuple(f.name for f in fields(kind))

    def check(value: Any, name: str) -> Any:
        if value is None or isinstance(value, kind):
            return value
        return kind(**_check_keys(value, name, names))

    return check


@dataclass(frozen=True)
class Cell:
    """One cell of the validation grid."""

    half_life: float
    phi: float
    seed: int


@dataclass(frozen=True)
class Prereg:
    """Every field is required. Do not add a default to any of them."""

    # Panel, the same in every cell.
    sessions: int
    names: int
    panel_ic: float
    # The cells: every half-life with every phi and every seed.
    half_lives: tuple[float, ...]
    phis: tuple[float, ...]
    seeds: tuple[int, ...]
    # R3. A metric is kept only if it ranks the known-better book higher in at least this share of
    # the cells. Leads are those of ``tessera_stats.rank_ic.ic_by_lead``, where 0 is the same day.
    keep_share_of_cells: float
    ic_leads: tuple[int, ...]
    capture_ratio_proxy: Proxy | None
    response_latency_proxy: Proxy | None
    # R4. The blended target is weight_1 * (1-session) + weight_5 * (5-session).
    weight_1: float
    weight_5: float
    change_penalty: ChangePenalty | None
    # The control: s[t] = a * score[t] + (1 - a) * s[t - 1], so a = 1 does not smooth. Turnovers
    # match when they differ by at most this share of the learned version's.
    smoothing_factors: tuple[float, ...]
    turnover_match_tolerance: float

    def __post_init__(self) -> None:
        for name, check in _CHECKS.items():
            object.__setattr__(self, name, check(getattr(self, name), name))
        if not math.isclose(self.weight_1 + self.weight_5, 1.0, rel_tol=0.0, abs_tol=1e-9):
            raise _invalid("weight_1 and weight_5 must sum to 1")
        if self.ic_leads[-1] >= self.sessions:
            raise _invalid("every lead in ic_leads must be less than sessions")
        for cell in self.cells:
            try:
                self.synth_spec(cell, ARMS[0], ())
            except PanelRefused as refused:
                raise _invalid(f"the panel cannot be built for {cell}: {refused}") from None

    @property
    def cells(self) -> tuple[Cell, ...]:
        """The whole grid, in a fixed order."""
        return tuple(
            Cell(half_life, phi, seed)
            for half_life in self.half_lives
            for phi in self.phis
            for seed in self.seeds
        )

    def synth_spec(self, cell: Cell, arm: str, shifts: Iterable[Shift]) -> SynthSpec:
        """The panel spec of one cell. ``()`` plants no shift; None is refused, because the panel
        would then plant its own."""
        if shifts is None:
            raise DiagnosticsRefused("shifts_missing", "pass () for no planted shift")
        return SynthSpec(
            seed=cell.seed,
            sessions=self.sessions,
            names=self.names,
            arm=arm,
            ic=self.panel_ic,
            half_life=cell.half_life,
            phi=cell.phi,
            shifts=tuple(shifts),
            reducible_share=PANEL_REDUCIBLE_SHARE,
            log_vol_sd=PANEL_LOG_VOL_SD,
            universe_size=None,  # the panel's own share of the names
            start=PANEL_START,
            replay_policy=PANEL_REPLAY_POLICY,
        )

    @classmethod
    def from_mapping(cls, value: Any) -> Prereg:
        """Strict: unknown and missing fields are refused by name."""
        raw = dict(_check_keys(value, "the pre-registration", ("format", "evidence", *_CHECKS)))
        if raw.pop("format") != PREREG_FORMAT:
            raise _invalid(f"format must be {PREREG_FORMAT}")
        if raw.pop("evidence") != EVIDENCE:
            raise _invalid(f"evidence must be {EVIDENCE}")
        return cls(**raw)

    def to_mapping(self) -> dict[str, Any]:
        """Plain JSON types, including ``format`` and ``evidence``."""
        body: dict[str, Any] = {"format": PREREG_FORMAT, "evidence": EVIDENCE}
        for name in _CHECKS:
            value = getattr(self, name)
            if isinstance(value, tuple):
                value = list(value)
            elif isinstance(value, Proxy | ChangePenalty):
                value = {f.name: getattr(value, f.name) for f in fields(value)}
            body[name] = value
        return body

    @property
    def digest(self) -> str:
        return prereg_digest(self)


_CHECKS: dict[str, Callable[[Any, str], Any]] = {
    # SynthSpec also enforces the panel's least size, the upper limit on the IC, and that each phi
    # can go with each half-life.
    "sessions": _count,
    "names": _count,
    "panel_ic": _above_zero,  # with nothing planted, no book is known to be better
    "half_lives": _increasing(_above_zero),
    "phis": _increasing(_number),
    "seeds": _increasing(_integer),
    "keep_share_of_cells": _share,
    "ic_leads": _increasing(_lead),
    "capture_ratio_proxy": _nullable(Proxy),
    "response_latency_proxy": _nullable(Proxy),
    "weight_1": _inside_unit,  # a weight of 0 or 1 would not be a blend
    "weight_5": _inside_unit,
    "change_penalty": _nullable(ChangePenalty),
    "smoothing_factors": _increasing(_share),
    "turnover_match_tolerance": _inside_unit,
}


def prereg_digest(prereg: Prereg) -> str:
    return hashlib.sha256(canonical_bytes(prereg.to_mapping())).hexdigest()


def require_digest(prereg: Prereg, expected: str) -> Prereg:
    """The pre-registration, refused unless it has the digest recorded before the run."""
    if prereg_digest(prereg) != expected:
        raise DiagnosticsRefused(
            "prereg_digest_mismatch", "the pre-registration is not the one that was recorded"
        )
    return prereg


def parse_prereg(text: str | bytes) -> Prereg:
    """A pre-registration from JSON text (the object itself, not the pinned form)."""
    return Prereg.from_mapping(parse_json(text))


def load_prereg(path: str | os.PathLike[str], *, expected_digest: str | None = None) -> Prereg:
    """A pre-registration from a JSON file, checked against ``expected_digest`` if given."""
    prereg = parse_prereg(Path(path).read_bytes())
    return prereg if expected_digest is None else require_digest(prereg, expected_digest)


def write_pinned(path: str | os.PathLike[str], prereg: Prereg) -> str:
    """Write ``{"prereg": ..., "digest": ...}`` to a new file and return the digest."""
    digest = prereg_digest(prereg)
    data = canonical_bytes({"prereg": prereg.to_mapping(), "digest": digest}) + b"\n"
    try:
        with open(path, "xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError:
        raise DiagnosticsRefused("prereg_exists", "a pinned file is never overwritten") from None
    return digest


def load_pinned(path: str | os.PathLike[str], *, expected_digest: str | None = None) -> Prereg:
    """The pinned pre-registration, refused unless its content still has the recorded digest (and
    ``expected_digest``, if given: a file edited and pinned again agrees with itself)."""
    raw = _check_keys(parse_json(Path(path).read_bytes()), "the pinned file", ("prereg", "digest"))
    prereg = require_digest(Prereg.from_mapping(raw["prereg"]), raw["digest"])
    return prereg if expected_digest is None else require_digest(prereg, expected_digest)
