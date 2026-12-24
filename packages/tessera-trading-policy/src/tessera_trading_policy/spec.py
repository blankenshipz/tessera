"""The policy spec: every setting of the engine, validated, frozen and digested.

Settings that carry an economic judgement have no default and must be given. Every other default is
a field below, so it is part of the digest and visible in ``to_dict()``. Live trading is not a mode.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

from ._canon import PolicyError, digest, finite, plain

SPEC_FORMAT = "tessera-trading-policy-spec-v1"
MODES = ("dry_run", "paper")
RETURN_SOURCES = ("quantile_median", "pinned_rank", "calibrated_rank")
SCHEDULE_STYLES = ("twap", "vwap")
#: Written on every output of this package. There is no setting that changes it.
LIVE_EXECUTION = "disabled"

SPEC_INVALID = "policy_spec_invalid"
SPEC_DIGEST_MISMATCH = "policy_spec_digest_mismatch"
LIVE_REFUSED = "live_execution_refused"

_REQUIRED: Any = object()


def check_mode(mode: Any) -> str:
    if mode in MODES:
        return mode
    if isinstance(mode, str) and "live" in mode.lower():
        raise PolicyError(LIVE_REFUSED, "this package plans on paper only and has no live mode")
    raise PolicyError(SPEC_INVALID, f"mode must be one of {list(MODES)}")


@dataclass(frozen=True, kw_only=True)
class PolicySpec:
    """Returns, variances and uncertainties are per session, weights are fractions of NAV."""

    # No defaults: these decide how the book trades.
    risk_aversion: float = _REQUIRED  # multiplies the variance of the book
    uncertainty_aversion: float = _REQUIRED  # expected return given up per unit of uncertainty
    cost_bps_per_side: float = _REQUIRED
    turnover_penalty_bps: float = _REQUIRED  # per side, on top of the cost; steers, is not charged
    return_source: str = _REQUIRED

    mode: str = "dry_run"
    planning_periods: int = 3
    # pinned_rank: the return over the whole horizon of the best-ranked name over the middle one.
    rank_scale_1d: float | None = None
    rank_scale_5d: float | None = None
    # calibrated_rank: dates needed, and the dates at which the fitted slope is shrunk by half.
    calibration_min_dates: int = 20
    calibration_half_weight_dates: int = 60
    # Expected market return, added times beta. At 0, only a forecast can justify holding risk.
    market_premium: float = 0.0

    risk_lookback: int = 120  # most recent sessions used
    risk_min_history: int = 40  # returns a name needs to be modelled
    risk_shrinkage: float = 0.2  # beta towards 1, specific variance towards the average

    band_weight: float = 0.001
    band_per_uncertainty: float = 0.05  # extra band, in weight, per unit of uncertainty
    max_band_weight: float = 0.02

    schedule_style: str = "twap"
    schedule_slices: int = 6
    schedule_max_participation: float = 0.05
    volume_profile: tuple[float, ...] | None = None  # share of the day's volume in each slice

    scenario_count: int = 200
    scenario_seed: int = 0

    solver_max_iterations: int = 5000
    solver_tolerance: float = 1e-7  # bound on the residuals, not on the distance to the optimum

    def __post_init__(self) -> None:
        missing = [f.name for f in fields(self) if getattr(self, f.name) is _REQUIRED]
        if missing:
            raise PolicyError(SPEC_INVALID, f"missing required fields {missing}")
        check_mode(self.mode)
        self._number("risk_aversion", above=0.0)
        for name in ("uncertainty_aversion", "band_per_uncertainty"):
            self._number(name, low=0.0)
        for name in ("cost_bps_per_side", "turnover_penalty_bps"):
            self._number(name, low=0.0, high=10_000.0)
        for name in ("risk_shrinkage", "band_weight", "max_band_weight"):
            self._number(name, low=0.0, high=1.0)
        self._number("market_premium", low=-1.0, high=1.0)
        self._number("schedule_max_participation", above=0.0, high=1.0)
        self._number("solver_tolerance", above=0.0, high=1e-3)
        self._whole("planning_periods", 2, 3)
        self._whole("calibration_min_dates", 1, 10_000)
        self._whole("calibration_half_weight_dates", 0, 10_000)
        self._whole("risk_min_history", 3, 10_000)
        self._whole("risk_lookback", self.risk_min_history, 10_000)
        self._whole("schedule_slices", 1, 1_000)
        self._whole("scenario_count", 2, 100_000)
        self._whole("scenario_seed", 0, 2**63 - 1)
        self._whole("solver_max_iterations", 1, 1_000_000)
        if self.max_band_weight < self.band_weight:
            raise PolicyError(SPEC_INVALID, "max_band_weight is below band_weight")
        if self.return_source not in RETURN_SOURCES:
            raise PolicyError(SPEC_INVALID, f"return_source must be one of {list(RETURN_SOURCES)}")
        for name in ("rank_scale_1d", "rank_scale_5d"):
            if getattr(self, name) is not None:
                if self.return_source != "pinned_rank":
                    raise PolicyError(SPEC_INVALID, f"{name} goes with pinned_rank only")
                self._number(name, low=0.0, high=1.0)
        if self.return_source == "pinned_rank" and self.rank_scale_1d is None:
            raise PolicyError(SPEC_INVALID, "pinned_rank needs rank_scale_1d")
        self._schedule()

    def _schedule(self) -> None:
        if self.schedule_style not in SCHEDULE_STYLES:
            raise PolicyError(
                SPEC_INVALID, f"schedule_style must be one of {list(SCHEDULE_STYLES)}"
            )
        if (self.schedule_style == "vwap") != (self.volume_profile is not None):
            raise PolicyError(SPEC_INVALID, "a volume_profile goes with vwap, and vwap needs one")
        if self.volume_profile is None:
            return
        if not isinstance(self.volume_profile, (list, tuple)):
            raise PolicyError(SPEC_INVALID, "volume_profile must be a list")
        profile = tuple(
            finite(share, "volume_profile", SPEC_INVALID, above=0.0)
            for share in self.volume_profile
        )
        if len(profile) != self.schedule_slices or abs(math.fsum(profile) - 1.0) > 1e-9:
            raise PolicyError(SPEC_INVALID, "volume_profile needs one share a slice, summing to 1")
        object.__setattr__(self, "volume_profile", profile)

    def _number(self, name: str, **bounds: float) -> None:
        # One form per value, so 10 and 10.0 cannot give different digests.
        object.__setattr__(self, name, finite(getattr(self, name), name, SPEC_INVALID, **bounds))

    def _whole(self, name: str, low: int, high: int) -> None:
        value = getattr(self, name)
        if type(value) is not int or not low <= value <= high:
            raise PolicyError(SPEC_INVALID, f"{name} must be a whole number from {low} to {high}")

    def to_dict(self) -> dict[str, Any]:
        return plain(self)

    @property
    def spec_digest(self) -> str:
        """SHA-256 of the canonical JSON of the format name and every field."""
        return digest({"format": SPEC_FORMAT, "spec": self})


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("a field is given twice")
    return out


def load_policy_spec(
    data_or_path: Mapping[str, Any] | str | Path, *, expected_digest: str | None = None
) -> PolicySpec:
    """A spec from a mapping or a JSON file. Unknown fields are refused, and so is a spec whose
    digest is not the pinned ``expected_digest``."""
    data: Any = data_or_path
    if isinstance(data, (str, Path)):
        try:
            data = json.loads(Path(data).read_text("utf-8"), object_pairs_hook=_unique)
        except (OSError, ValueError, RecursionError) as error:
            raise PolicyError(SPEC_INVALID, f"the spec could not be read: {error}") from error
    if not isinstance(data, Mapping):
        raise PolicyError(SPEC_INVALID, "a spec must be an object")
    unknown = sorted(str(key) for key in set(data) - {f.name for f in fields(PolicySpec)})
    if unknown:
        raise PolicyError(SPEC_INVALID, f"unknown fields {unknown}")
    spec = PolicySpec(**data)
    if expected_digest is not None and spec.spec_digest != expected_digest:
        raise PolicyError(SPEC_DIGEST_MISMATCH, f"the spec's digest is {spec.spec_digest}")
    return spec
