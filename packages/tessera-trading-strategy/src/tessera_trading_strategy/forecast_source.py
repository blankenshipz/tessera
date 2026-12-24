"""Forecasts made elsewhere, read and checked before a run trades on them.

A spec with a ``forecast_source`` takes its scores from ``forecasts/`` in the inputs instead of
fitting the ridge, and its ``model_kind`` names their producer. The files are in the forecast
package's ``tessera-trading-forecast-v1`` format, in one of two layouts::

    "files"    forecasts/<producer>__<as_of>.jsonl, one for each decision session, as
               ``forecast_filename`` names them, and nothing else
    "bundle"   forecasts/forecasts.jsonl and nothing else: an earlier run's own output

**What is checked.** Every file is canonical, from the declared producer, and made-up exactly when
the spec is. There is one for each decision session, as of that session's decision time, and none
for any other time. Pinned digests match.

**Names.** A session's scores must cover every universe member that has a feature row there: the
names the run's own model would score. A member without one (short history, unusable data) may be
scored too. A name outside the universe at that decision time is refused, because the book would
trade it. Membership is the feature table's, which uses only what was known at that time.

**What cannot be checked.** ``as_of`` is what the producer says. Nothing here can show that a model
made elsewhere saw no later data.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any

from tessera_trading_forecast.records import (
    ForecastFile,
    ForecastRecordError,
    forecast_filename,
    parse_forecast_bytes,
)

from .book_step import SessionForecast
from .errors import (
    FORECAST_AS_OF_MISMATCH,
    FORECAST_DIGEST_MISMATCH,
    FORECAST_FILE_INVALID,
    FORECAST_NAMES_MISSING,
    FORECAST_NAMES_UNEXPECTED,
    FORECAST_PRODUCER_MISMATCH,
    FORECAST_SESSION_MISSING,
    FORECAST_SOURCE_INVALID,
    FORECAST_SYNTHETIC_MISMATCH,
    StrategyError,
)
from .feature_table import FeatureTable
from .forecast_step import session_forecast
from .spec import BUNDLE_LAYOUT, StrategySpec

FORECASTS_DIR = "forecasts"
FORECASTS_FILE = "forecasts.jsonl"


@dataclass(frozen=True)
class ExternalForecasts:
    """Checked files. ``bundle`` holds them byte for byte, as the run writes them out."""

    layout: str
    producer: str
    forecasts: tuple[SessionForecast, ...]
    bundle: bytes

    @property
    def bundle_sha256(self) -> str:
        return sha256(self.bundle).hexdigest()

    def summary(self) -> dict[str, Any]:
        return {
            "layout": self.layout,
            "producer": self.producer,
            "files": len(self.forecasts),
            "bundle_sha256": self.bundle_sha256,
        }


def bundle_files(files: Mapping[str, bytes]) -> bytes:
    """The files as one: a line for each, in name order, with its name, its sha256 and its text.
    The same files always give the same bytes."""
    lines = []
    for name in sorted(files):
        line = {
            "name": name,
            "sha256": sha256(files[name]).hexdigest(),
            "content": files[name].decode("utf-8"),
        }
        lines.append(json.dumps(line, sort_keys=True, separators=(",", ":")) + "\n")
    return "".join(lines).encode("ascii")


def _bad_source(detail: str) -> StrategyError:
    return StrategyError(FORECAST_SOURCE_INVALID, detail)


def _split(bundle: bytes) -> dict[str, bytes]:
    """The files of a bundle whose lines match their own digests."""
    files: dict[str, bytes] = {}
    for number, line in enumerate(bundle.splitlines(), start=1):
        try:
            item = json.loads(line)
            if set(item) != {"name", "sha256", "content"}:
                raise ValueError("it needs exactly name, sha256 and content")
            name, content = item["name"], item["content"].encode("utf-8")
            if not isinstance(name, str) or name in files:
                raise ValueError(f"{name!r} is not a new file name")
        except (AttributeError, TypeError, ValueError, RecursionError) as error:
            raise _bad_source(f"{FORECASTS_FILE} line {number}: {error}") from error
        if sha256(content).hexdigest() != item["sha256"]:
            raise StrategyError(FORECAST_DIGEST_MISMATCH, f"{name} is not the file bundled")
        files[name] = content
    if bundle_files(files) != bundle:
        raise _bad_source(f"{FORECASTS_FILE} is not in the form a run writes it")
    return files


def _read_layout(directory: Path, layout: str) -> dict[str, bytes]:
    if not directory.is_dir():
        raise _bad_source(f"the spec has a forecast_source, but {directory} is not a directory")
    paths = sorted(directory.iterdir())
    for path in paths:
        wanted = (path.name == FORECASTS_FILE) == (layout == BUNDLE_LAYOUT)
        if not wanted or path.suffix != ".jsonl" or not path.is_file():
            raise _bad_source(f"{path} does not belong in the {layout!r} layout")
    if not paths:
        raise _bad_source(f"{directory} is empty")
    if layout == BUNDLE_LAYOUT:
        return _split(paths[0].read_bytes())
    return {path.name: path.read_bytes() for path in paths}


def _parse(name: str, content: bytes, spec: StrategySpec, times: Mapping[str, str]) -> ForecastFile:
    """One file, checked on its own. ``times`` maps each decision time to its session."""
    try:
        found = parse_forecast_bytes(content)
    except (ForecastRecordError, RecursionError) as error:
        raise StrategyError(FORECAST_FILE_INVALID, f"{name}: {error}") from error
    if found.producer != spec.model_kind:
        raise StrategyError(
            FORECAST_PRODUCER_MISMATCH,
            f"{name} was made by {found.producer!r}, the spec's model_kind is {spec.model_kind!r}",
        )
    if found.synthetic != spec.synthetic:
        raise StrategyError(
            FORECAST_SYNTHETIC_MISMATCH,
            f"{name} has synthetic {found.synthetic}, the spec has {spec.synthetic}",
        )
    if found.as_of not in times:
        raise StrategyError(
            FORECAST_AS_OF_MISMATCH,
            f"{name} is as of {found.as_of}, which is no session's decision time in this run",
        )
    expected = forecast_filename(found.producer, found.as_of)
    if name != expected:
        # A name in the right form states another time than the content does.
        dated = name.startswith(f"{found.producer}__")
        raise StrategyError(
            FORECAST_AS_OF_MISMATCH if dated else FORECAST_FILE_INVALID,
            f"{name} is as of {found.as_of}, so its name must be {expected}",
        )
    return found


def read_external_forecasts(
    inputs_dir: str | Path, spec: StrategySpec, decisions: Mapping[str, str]
) -> ExternalForecasts:
    """Every check that needs no feature table. ``decisions`` maps each decision session to its
    decision time as text."""
    source = spec.forecast_source
    if source is None:
        raise _bad_source("the spec has no forecast_source")
    files = _read_layout(Path(inputs_dir) / FORECASTS_DIR, source.layout)
    pins = None if source.files_sha256 is None else dict(source.files_sha256)
    times = {as_of: session for session, as_of in decisions.items()}
    found: dict[str, SessionForecast] = {}
    for name, content in files.items():
        if pins is not None and pins.get(name) != (digest := sha256(content).hexdigest()):
            raise StrategyError(
                FORECAST_DIGEST_MISMATCH,
                f"{name} has sha256 {digest}, the spec pins {pins.get(name, 'no such file')}",
            )
        parsed = _parse(name, content, spec, times)
        session = times[parsed.as_of]
        found[session] = session_forecast(parsed, session, spec.target, spec.horizon)
    if missing := sorted(decisions.keys() - found.keys()):
        raise StrategyError(
            FORECAST_SESSION_MISSING,
            f"{len(missing)} of {len(decisions)} decision sessions have no forecast file, the "
            f"first being {missing[0]}, decided at {decisions[missing[0]]}",
        )
    if pins is not None and (absent := sorted(pins.keys() - files.keys())):
        raise StrategyError(
            FORECAST_DIGEST_MISMATCH, f"the spec pins {absent[0]}, which was not supplied"
        )
    bundle = bundle_files(files)
    if source.bundle_sha256 not in (None, digest := sha256(bundle).hexdigest()):
        raise StrategyError(
            FORECAST_DIGEST_MISMATCH,
            f"the forecasts bundle to {digest}, the spec pins {source.bundle_sha256}",
        )
    ordered = tuple(found[session] for session in sorted(found))
    return ExternalForecasts(source.layout, spec.model_kind, ordered, bundle)


def check_forecast_names(external: ExternalForecasts, table: FeatureTable) -> None:
    """Refuse a session whose scores miss a required name or hold one outside the universe.

    Every universe member of a session is in exactly one of the table's three lists."""
    required: dict[str, set[str]] = {}
    for row in table.rows:
        required.setdefault(row.as_of, set()).add(row.instrument)
    others: dict[str, set[str]] = {}
    for item in (*table.insufficient_history, *table.refused):
        others.setdefault(item.session, set()).add(item.entity)
    for forecast in external.forecasts:
        needed = required.get(forecast.as_of, set())
        if missing := sorted(needed - forecast.scores.keys()):
            raise StrategyError(
                FORECAST_NAMES_MISSING,
                f"{forecast.session}: {len(missing)} of {len(needed)} names with features have "
                f"no rank score, the first being {missing[0]}",
            )
        members = needed | others.get(forecast.session, set())
        if outside := sorted(forecast.scores.keys() - members):
            raise StrategyError(
                FORECAST_NAMES_UNEXPECTED,
                f"{forecast.session}: {len(outside)} scored names are not in the universe at "
                f"{forecast.as_of}, the first being {outside[0]}",
            )
