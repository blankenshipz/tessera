"""The digest-pinned pre-registration: every number the screen needs, fixed before any run.

The design lists these values as open decisions, so none has a default here: a missing one is
refused by name, never filled in. The no-shift case is always run and is not part of the grid.

``Prereg`` validates however it is built. Its digest is the SHA-256 of its canonical JSON, in which
every real-valued field is a float, so ``1`` and ``1.0`` in an input file pin the same digest.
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

PREREG_FORMAT = "tessera-trading-shiftbench-prereg-v1"

# The panel's two settings that are not numbers. Fixed here, and always passed, so that a changed
# panel default cannot move a pinned run.
PANEL_START = "2024-01-02"  # labels the synthetic calendar
PANEL_REPLAY_POLICY = "provisional_all"

# The owner's decision for the case the design leaves open: B was cut on the no-shift rule.
# The pair is cut only if its own no-shift IC loss against A (``cost_of_adapting``) exceeds
# ``b_no_shift_margin``.
D_PAIR_REPLAY_IF_WITHIN_MARGIN = "replay_if_pair_no_shift_within_margin"
# The pair is judged by D-sim's own rule only.
D_PAIR_REPLAY_REGARDLESS = "replay_regardless"
# The pair is cut together with B.
D_PAIR_NO_REPLAY = "no_replay"
D_PAIR_CHOICES = (D_PAIR_REPLAY_IF_WITHIN_MARGIN, D_PAIR_REPLAY_REGARDLESS, D_PAIR_NO_REPLAY)

# How D-sim's results on the recurring shift types combine. Magnitudes of different types are in
# different units, so each type is always read on its own.
D_TYPE_ALL_MUST_PASS = "all_types_must_pass"  # cut if any type fails
D_TYPE_ANY_PASSES = "any_type_passes"  # cut only if every type fails
D_TYPE_CHOICES = (D_TYPE_ALL_MUST_PASS, D_TYPE_ANY_PASSES)


class ShiftBenchRefused(ValueError):  # noqa: N818 - condition name, as in the peer packages
    """A coded refusal. ``str()`` is ``code: detail``."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def _invalid(detail: str) -> ShiftBenchRefused:
    return ShiftBenchRefused("prereg_invalid", detail)


def canonical_bytes(value: Any) -> bytes:
    """Sorted keys, compact separators, ASCII, no NaN or infinity."""
    try:
        text = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError) as error:
        raise ShiftBenchRefused("not_canonical_json", str(error)) from None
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
    except ShiftBenchRefused:
        raise
    except (ValueError, RecursionError) as error:
        raise _invalid(f"not JSON: {error}") from None


def _check_keys(value: Any, where: str, required: tuple[str, ...]) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise _invalid(f"{where} must be an object")
    unknown = sorted(str(key) for key in value if key not in required)
    if unknown:
        raise ShiftBenchRefused("prereg_field_unknown", f"{where}: {', '.join(unknown)}")
    missing = [key for key in required if key not in value]
    if missing:
        raise ShiftBenchRefused("prereg_field_missing", f"{where}: {', '.join(missing)}")
    return value


def _integer(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _invalid(f"{name} must be a whole number")
    return value


def _count(value: Any, name: str) -> int:
    if _integer(value, name) < 1:
        raise _invalid(f"{name} must be at least 1")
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


_at_least_zero = _real(lambda x: x >= 0, "at least 0")
_above_zero = _real(lambda x: x > 0, "greater than 0")
_zero_to_one = _real(lambda x: 0 <= x <= 1, "in [0, 1]")
_share = _real(lambda x: 0 < x <= 1, "in (0, 1]")
_inside_unit = _real(lambda x: 0 < x < 1, "strictly between 0 and 1")


@dataclass(frozen=True)
class PlantedShift:
    """One planted shift, run at each magnitude. ``magnitudes`` is strictly increasing, so the
    last is the largest plausible one. ``duration`` None means it holds to the end."""

    type: str
    onset: int
    magnitudes: tuple[float, ...]
    duration: int | None

    def __post_init__(self) -> None:
        if not isinstance(self.magnitudes, list | tuple) or not self.magnitudes:
            raise _invalid("a shift's magnitudes must be a non-empty list")
        sizes = tuple(_number(size, "a shift magnitude") for size in self.magnitudes)
        if any(a >= b for a, b in zip(sizes, sizes[1:], strict=False)):
            raise _invalid("a shift's magnitudes must be strictly increasing")
        object.__setattr__(self, "magnitudes", sizes)
        try:
            for size in sizes:
                self.at(size)
        except PanelRefused as refused:
            raise _invalid(f"the panel cannot plant this shift: {refused}") from None

    def at(self, magnitude: float) -> Shift:
        """The panel generator's shift at one magnitude."""
        return Shift(self.type, self.onset, magnitude, self.duration)

    @classmethod
    def from_mapping(cls, value: Any, where: str) -> PlantedShift:
        return cls(**_check_keys(value, where, tuple(f.name for f in fields(cls))))

    def to_mapping(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "onset": self.onset,
            "magnitudes": list(self.magnitudes),
            "duration": self.duration,
        }


def _grid(value: Any, name: str) -> tuple[PlantedShift, ...]:
    if not isinstance(value, list | tuple) or not value:
        raise _invalid(f"{name} must be a list with at least one shift")
    grid = tuple(
        item
        if isinstance(item, PlantedShift)
        else PlantedShift.from_mapping(item, f"{name}[{index}]")
        for index, item in enumerate(value)
    )
    if len({(shift.type, shift.onset) for shift in grid}) != len(grid):
        raise _invalid(f"{name} lists the same type and onset twice")
    return grid


def _one_of(choices: tuple[str, ...]) -> Callable[[Any, str], str]:
    def check(value: Any, name: str) -> str:
        if not isinstance(value, str) or value not in choices:
            raise _invalid(f"{name} must be one of {', '.join(choices)}")
        return value

    return check


@dataclass(frozen=True)
class Prereg:
    """Every field is required. Do not add a default to any of them."""

    # Panel. The label maturity lag is fixed by the panel's design, so it is not a field.
    seed: int
    sessions: int
    names: int
    panel_ic: float
    panel_half_life: float
    panel_phi: float
    panel_reducible_share: float
    panel_log_vol_sd: float
    panel_universe_size: int
    shift_grid: tuple[PlantedShift, ...]
    # B: rank-IC units.
    b_minimum_detectable_difference: float
    b_no_shift_margin: float
    # C: non-inferiority on CRPS and QLIKE, superiority on the tail score, and how far the PIT's
    # tail mass may fall below nominal.
    c_crps_margin: float
    c_qlike_margin: float
    c_tail_threshold: float
    c_pit_tail_tolerance: float
    # D-sim against D-rec.
    d_crps_threshold: float
    d_coverage_tolerance: float
    d_no_shift_margin: float
    d_state_shift_tie_strength: float
    d_fallback_day_share: float
    d_shift_type_rule: str
    nominal_coverage: float
    d_pair_when_b_cut_no_shift: str
    # Rollback detector (CUSUM).
    rollback_cusum_threshold: float
    rollback_cusum_scale: float
    rollback_cusum_allowance: float
    # Contestant settings the design does not fix. D-rec's half-life is matched to D-sim's
    # effective sample size, so it is not a field.
    b_rls_forgetting: float
    b_rls_ridge: float
    b_daily_move_cap: float
    a_frozen_sessions: int
    long_window_sessions: int
    d_recent_window: int

    def __post_init__(self) -> None:
        for name, check in _CHECKS.items():
            object.__setattr__(self, name, check(getattr(self, name), name))
        if self.long_window_sessions <= self.a_frozen_sessions:
            raise _invalid("long_window_sessions must be greater than a_frozen_sessions")
        for name in ("long_window_sessions", "d_recent_window"):
            if getattr(self, name) >= self.sessions:
                raise _invalid(f"{name} must be less than sessions")
        try:
            for shift in self.shift_grid:
                self.synth_spec(ARMS[0], (shift.at(shift.magnitudes[-1]),))
        except PanelRefused as refused:
            raise _invalid(f"the panel cannot be built: {refused}") from None
        self._check_fixed_settings()

    def _check_fixed_settings(self) -> None:
        """The limits set by constants of the contestants, whose modules import this one."""
        from .contestants_basic import MATURITY_LAG
        from .contestants_c import PIT_TAIL
        from .contestants_d import MIN_HISTORY, PURGE_SESSIONS

        if self.c_pit_tail_tolerance >= 2 * PIT_TAIL:
            raise _invalid(f"c_pit_tail_tolerance must be less than {2 * PIT_TAIL}")
        needed = self.d_recent_window + PURGE_SESSIONS + MIN_HISTORY
        if self.a_frozen_sessions < needed:
            raise _invalid(f"a_frozen_sessions must be at least {needed} for this d_recent_window")
        # D-sim is only read where a scored shift has happened before.
        if not any(
            self.a_frozen_sessions <= entry.onset < self.sessions - MATURITY_LAG
            and earlier.type == entry.type
            and earlier.duration is not None
            and earlier.onset + earlier.duration <= entry.onset
            for entry in self.shift_grid
            for earlier in self.shift_grid
        ):
            raise _invalid("shift_grid has no recurring scored shift")

    def synth_spec(self, arm: str, shifts: Iterable[Shift]) -> SynthSpec:
        """The panel spec for one arm. Every setting is passed, so no panel default is used.
        ``()`` is the no-shift case; None is refused, because the panel would plant its own."""
        if shifts is None:
            raise ShiftBenchRefused("shifts_missing", "pass () for the no-shift case")
        return SynthSpec(
            seed=self.seed,
            sessions=self.sessions,
            names=self.names,
            arm=arm,
            ic=self.panel_ic,
            half_life=self.panel_half_life,
            phi=self.panel_phi,
            shifts=tuple(shifts),
            reducible_share=self.panel_reducible_share,
            log_vol_sd=self.panel_log_vol_sd,
            universe_size=self.panel_universe_size,
            start=PANEL_START,
            replay_policy=PANEL_REPLAY_POLICY,
        )

    @classmethod
    def from_mapping(cls, value: Any) -> Prereg:
        """Strict: unknown and missing fields are refused by name."""
        raw = dict(_check_keys(value, "the pre-registration", ("format", *_CHECKS)))
        if raw.pop("format") != PREREG_FORMAT:
            raise _invalid(f"format must be {PREREG_FORMAT}")
        return cls(**raw)

    def to_mapping(self) -> dict[str, Any]:
        """Plain JSON types, including ``format``."""
        body = {name: getattr(self, name) for name in _CHECKS}
        body["shift_grid"] = [shift.to_mapping() for shift in self.shift_grid]
        return {"format": PREREG_FORMAT, **body}

    @property
    def digest(self) -> str:
        return prereg_digest(self)


_CHECKS: dict[str, Callable[[Any, str], Any]] = {
    "seed": _integer,
    "sessions": _count,
    "names": _count,
    # SynthSpec also enforces the upper limit on the IC, and that phi can go with the half-life.
    "panel_ic": _at_least_zero,
    "panel_half_life": _above_zero,
    "panel_phi": _number,
    "panel_reducible_share": _zero_to_one,
    "panel_log_vol_sd": _zero_to_one,
    "panel_universe_size": _count,
    "shift_grid": _grid,
    "b_minimum_detectable_difference": _at_least_zero,
    "b_no_shift_margin": _at_least_zero,
    "c_crps_margin": _at_least_zero,
    "c_qlike_margin": _at_least_zero,
    "c_tail_threshold": _at_least_zero,
    "c_pit_tail_tolerance": _at_least_zero,
    "d_crps_threshold": _at_least_zero,
    "d_coverage_tolerance": _at_least_zero,
    "d_no_shift_margin": _at_least_zero,
    "d_state_shift_tie_strength": _zero_to_one,
    "d_fallback_day_share": _share,
    "d_shift_type_rule": _one_of(D_TYPE_CHOICES),
    "nominal_coverage": _inside_unit,
    "d_pair_when_b_cut_no_shift": _one_of(D_PAIR_CHOICES),
    "rollback_cusum_threshold": _above_zero,
    "rollback_cusum_scale": _above_zero,
    "rollback_cusum_allowance": _at_least_zero,
    "b_rls_forgetting": _share,
    "b_rls_ridge": _above_zero,
    "b_daily_move_cap": _above_zero,
    "a_frozen_sessions": _count,
    "long_window_sessions": _count,
    "d_recent_window": _count,
}


def parse_prereg(text: str | bytes) -> Prereg:
    """A pre-registration from JSON text (the object itself, not the pinned form)."""
    return Prereg.from_mapping(parse_json(text))


def prereg_digest(prereg: Prereg) -> str:
    return hashlib.sha256(canonical_bytes(prereg.to_mapping())).hexdigest()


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
        raise ShiftBenchRefused("prereg_exists", "a pinned file is never overwritten") from None
    return digest


def load_pinned(path: str | os.PathLike[str]) -> Prereg:
    """The pinned pre-registration, refused unless its content still has the recorded digest."""
    raw = _check_keys(parse_json(Path(path).read_bytes()), "the pinned file", ("prereg", "digest"))
    prereg = Prereg.from_mapping(raw["prereg"])
    if raw["digest"] != prereg_digest(prereg):
        raise ShiftBenchRefused(
            "prereg_digest_mismatch", "the pre-registration is not the one that was pinned"
        )
    return prereg
