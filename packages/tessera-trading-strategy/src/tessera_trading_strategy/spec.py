"""The strategy spec: every setting of one strategy run, validated, frozen and digested.

Dates from 2023-01-01 on are sealed. A spec may seal an earlier start, never a later one, and a
spec whose dates reach the sealed window is refused, synthetic or not.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .errors import INVALID_STRATEGY_SPEC, SEALED_WINDOW_FORBIDDEN, StrategyError

if TYPE_CHECKING:
    from tessera_trading_book import EnvelopeConfig, GuardLimits

    from .risk_controls import LimitSettings

SPEC_FORMAT = "tessera-trading-strategy-spec-v1"
SEALED_WINDOW_START = "2023-01-01"
CALENDARS = ("nyse", "rows")
REPLAY_POLICIES = ("next_open",)
FILES_LAYOUT, BUNDLE_LAYOUT = "files", "bundle"
FORECAST_LAYOUTS = (FILES_LAYOUT, BUNDLE_LAYOUT)
# Added after specs had been digested, so an unset one is left out of the digest.
_OPTIONAL_SECTIONS = ("forecast_source", "limits", "envelope", "guard")

_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
# Marks a field the caller must supply, so leaving one out is a coded refusal, not a TypeError.
_REQUIRED: Any = object()


def _invalid(detail: str) -> StrategyError:
    return StrategyError(INVALID_STRATEGY_SPEC, detail)


def _day(value: Any, name: str) -> str:
    try:
        if isinstance(value, str) and date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    raise _invalid(f"{name} must be a real YYYY-MM-DD date")


def validate_date_not_sealed(date_str: str, sealed_window_start: str = SEALED_WINDOW_START) -> str:
    """``date_str`` if it is before the sealed window, else ``sealed_window_forbidden``.

    The window starts at the earlier of ``sealed_window_start`` and 2023-01-01, so an argument
    can never open the sealed window.
    """
    start = min(_day(sealed_window_start, "sealed_window_start"), SEALED_WINDOW_START)
    if _day(date_str, "date") >= start:
        raise StrategyError(
            SEALED_WINDOW_FORBIDDEN, f"{date_str} is in the sealed window, which starts {start}"
        )
    return date_str


@dataclass(frozen=True)
class ForecastSource:
    """Forecasts made elsewhere, laid out as :mod:`.forecast_source` says. Both pins are optional:
    ``bundle_sha256`` is of all files as one bundle, in either layout, and ``files_sha256`` maps
    every file name to its digest (kept here as sorted pairs)."""

    layout: str = _REQUIRED
    bundle_sha256: str | None = None
    files_sha256: Any = None

    def __post_init__(self) -> None:
        if self.layout not in FORECAST_LAYOUTS:
            raise _invalid(f"forecast_source.layout must be one of {list(FORECAST_LAYOUTS)}")
        self._digest(self.bundle_sha256, "bundle_sha256")
        if self.files_sha256 is None:
            return
        try:
            pins = dict(self.files_sha256)
        except (TypeError, ValueError):
            pins = {}
        if not pins or not all(isinstance(name, str) for name in pins):
            raise _invalid("forecast_source.files_sha256 must map file names to digests")
        for name, digest in pins.items():
            self._digest(digest or "", f"files_sha256[{name!r}]")
        object.__setattr__(self, "files_sha256", tuple(sorted(pins.items())))

    @staticmethod
    def _digest(value: Any, name: str) -> None:
        if value is not None and not (isinstance(value, str) and _SHA256.fullmatch(value)):
            raise _invalid(f"forecast_source.{name} must be a sha256 in lower-case hex")


def _forecast_source(value: Any) -> ForecastSource:
    if isinstance(value, ForecastSource):
        return value
    names = {field.name for field in fields(ForecastSource)}
    if not isinstance(value, Mapping) or set(value) - names:
        raise _invalid(f"forecast_source must be an object with fields from {sorted(names)}")
    return ForecastSource(**value)


@dataclass(frozen=True, kw_only=True)
class StrategySpec:
    """One strategy run. ``target``, ``horizon``, ``universe_size``,
    ``max_excluded_label_share`` and ``max_unresolved_delisting_share`` have no default: leaving
    one out is refused. The last four fields are off when unset, and may be given as the objects
    a spec file holds: see :mod:`.forecast_source` and :mod:`.risk_controls`."""

    target: str = _REQUIRED
    horizon: int = _REQUIRED  # sessions
    universe_size: int = _REQUIRED
    max_excluded_label_share: float = _REQUIRED  # the run refuses above this share, in [0, 1]
    # The run refuses when the book carries an ended name at its last price, for want of a usable
    # final return, in more than this share of the scored periods. In [0, 1].
    max_unresolved_delisting_share: float = _REQUIRED
    # Percent of ranked names a holding may fall to before it is sold: 70 is the book's
    # ``retain_top_fraction`` 0.70, which may not be below its 0.50 entry fraction.
    rank_buffer: int = 70
    band_bps: float = 10.0
    cost_bps_per_side: float = 10.0
    replay_policy: str = "next_open"
    calendar: str = "nyse"  # "rows" (sessions taken from the data) is for synthetic data only
    synthetic: bool = False
    sealed_window_start: str = SEALED_WINDOW_START
    start_date: str | None = None
    end_date: str | None = None  # inclusive
    model_kind: str = "ridge"  # with a forecast_source, the producer its files must name
    seed: int = 0
    forecast_source: ForecastSource | None = None
    limits: LimitSettings | None = None
    envelope: EnvelopeConfig | None = None
    guard: GuardLimits | None = None

    def __post_init__(self) -> None:
        missing = [f.name for f in fields(self) if getattr(self, f.name) is _REQUIRED]
        if missing:
            raise _invalid(f"missing required fields {missing}")
        self._name("target")
        self._name("model_kind")
        self._whole("horizon", 1, 252)
        self._whole("universe_size", 1, 10_000)
        self._whole("rank_buffer", 50, 100)
        self._whole("seed", 0, 2**63 - 1)
        self._number("max_excluded_label_share", 1.0)
        self._number("max_unresolved_delisting_share", 1.0)
        self._number("band_bps", 10_000.0)
        self._number("cost_bps_per_side", 10_000.0)
        if self.replay_policy not in REPLAY_POLICIES:
            raise _invalid(f"replay_policy must be one of {list(REPLAY_POLICIES)}")
        if not isinstance(self.synthetic, bool):
            raise _invalid("synthetic must be true or false")
        if self.calendar not in CALENDARS:
            raise _invalid(f"calendar must be one of {list(CALENDARS)}")
        if self.calendar == "rows" and not self.synthetic:
            raise _invalid('calendar "rows" is accepted only for synthetic data')
        self._dates()
        self._sections()

    def _sections(self) -> None:
        if self.forecast_source is not None:
            object.__setattr__(self, "forecast_source", _forecast_source(self.forecast_source))
        if self.has_risk_controls:
            from . import risk_controls  # needs the book package, which a plain spec does not

            for name in ("limits", "envelope", "guard"):
                if (value := getattr(self, name)) is not None:
                    read = getattr(risk_controls, f"read_{name}")
                    object.__setattr__(self, name, read(value))

    @property
    def has_risk_controls(self) -> bool:
        return any(part is not None for part in (self.limits, self.envelope, self.guard))

    def _dates(self) -> None:
        if _day(self.sealed_window_start, "sealed_window_start") > SEALED_WINDOW_START:
            raise StrategyError(
                SEALED_WINDOW_FORBIDDEN,
                f"sealed_window_start may not be after {SEALED_WINDOW_START}",
            )
        for name in ("start_date", "end_date"):
            value = getattr(self, name)
            if value is not None:
                validate_date_not_sealed(_day(value, name), self.sealed_window_start)
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise _invalid("start_date is after end_date")

    def _name(self, name: str) -> None:
        value = getattr(self, name)
        if not isinstance(value, str) or not _NAME.fullmatch(value):
            raise _invalid(f"{name} must be a lower-case name such as open_to_open_1d")

    def _whole(self, name: str, low: int, high: int) -> None:
        value = getattr(self, name)
        if type(value) is not int or not low <= value <= high:
            raise _invalid(f"{name} must be a whole number from {low} to {high}")

    def _number(self, name: str, high: float) -> None:
        value = getattr(self, name)
        # NaN compares false, so the range check refuses it too.
        if type(value) not in (int, float) or not 0 <= value <= high:
            raise _invalid(f"{name} must be a number from 0 to {high:g}")
        # One form per value, so 10, 10.0 and (for zero) -0.0 cannot give different digests.
        object.__setattr__(self, name, float(value) + 0.0)


def strategy_spec_digest(spec: StrategySpec) -> str:
    """SHA-256 of the canonical JSON of the format name and every field, except an optional
    section that is not set."""
    content = asdict(spec)
    for name in _OPTIONAL_SECTIONS:
        if content[name] is None:
            del content[name]
    text = json.dumps(
        {"format": SPEC_FORMAT, "spec": content},
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("a field is given twice")
    return out


def load_strategy_spec(data_or_path: Mapping[str, Any] | str | Path) -> StrategySpec:
    """A spec from a mapping, or from the JSON file at a path. Unknown fields are refused."""
    data: Any = data_or_path
    if isinstance(data, str | Path):
        try:
            data = json.loads(Path(data).read_text("utf-8"), object_pairs_hook=_unique)
        except (OSError, ValueError, RecursionError) as error:
            raise _invalid(f"the spec file could not be read: {error}") from error
    if not isinstance(data, Mapping):
        raise _invalid("a spec must be an object")
    unknown = sorted(str(key) for key in set(data) - {f.name for f in fields(StrategySpec)})
    if unknown:
        raise _invalid(f"unknown fields {unknown}")
    return StrategySpec(**data)
