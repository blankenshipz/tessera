"""``tessera-trading-forecast-v1``: one file per producer per as-of time.

The file is JSON Lines. The first line is the header and every other line is one row with
exactly the seven frozen columns::

    {"as_of":"2026-01-05T21:00:00Z","format":"tessera-trading-forecast-v1","producer":"ridge"}
    {"as_of":"2026-01-05T21:00:00Z","horizon":1,"instrument":"sm_a","output_id":"score",
     "output_type":"rank_score","target":"residual_return","value":0.25}

(each row is a single line). The header may also carry ``"synthetic": true``, which is omitted
when unset. ``as_of`` is the information cutoff: nothing known later may have been used.

**Output types.** ``rank_score`` has one row, ``output_id`` ``"score"``; larger means a higher
expected rank. ``quantile`` has all 23 levels of :data:`QUANTILE_LEVELS`, ``output_id`` being the
level to three decimals (``"0.025"``), with values that never decrease. ``sample`` has
``output_id`` ``"0"``, ``"1"``, ... without a gap.

**Direct horizons.** ``horizon`` is a whole number of sessions, and each (instrument, target,
horizon) has one direct output per output type. A forecast for five sessions is stated as such,
never as a chain of one-session steps, so any rollout field is refused.

**No actions.** The forecaster does not decide. A field, target or producer name that speaks of an
action, position, weight, order, trade or P&L is refused with its own code.

**Canonical bytes.** Keys sorted, compact separators, ASCII, one ``\\n`` after every line, rows in
the order of :func:`_row_key`, floats in Python's shortest round-trip form and ``-0.0`` as ``0.0``.
Equal content has equal bytes, so the sha256 of the bytes is the file's fingerprint, and
:func:`parse_forecast_bytes` accepts canonical bytes only.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

FORMAT = "tessera-trading-forecast-v1"
COLUMNS = ("as_of", "instrument", "target", "horizon", "output_type", "output_id", "value")
OUTPUT_TYPES = ("rank_score", "quantile", "sample")
SCORE_ID = "score"

#: The 23-level grid: 0.01, 0.025, 0.05 to 0.95 in steps of 0.05, 0.975, 0.99. Strictly
#: increasing and symmetric around 0.5, with extra levels in both tails.
QUANTILE_LEVELS: tuple[float, ...] = (
    0.01,
    0.025,
    *(round(step * 0.05, 2) for step in range(1, 20)),
    0.975,
    0.99,
)
QUANTILE_IDS: tuple[str, ...] = tuple(f"{level:.3f}" for level in QUANTILE_LEVELS)
_QUANTILE_INDEX = {output_id: index for index, output_id in enumerate(QUANTILE_IDS)}

_HEADER_REQUIRED = ("as_of", "format", "producer")
_HEADER_OPTIONAL = ("synthetic",)
# ``\Z``, not ``$``: ``$`` also matches before a trailing newline.
_TIME = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z")
_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}\Z")
_INSTRUMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/^=+-]{0,127}\Z")
_SAMPLE_ID = re.compile(r"^(?:0|[1-9][0-9]{0,6})\Z")

_ACTION_WORDS = frozenset(
    "action actions allocation allocations buy buys fill fills holdings notional order "
    "orders position positions profit profits quantity sell sells shares side sizing trade trades "
    "weight weights loss losses".split()
)
_ACTION_PARTS = ("pnl", "p&l", "profitandloss", "profitloss")
_ROLLOUT_WORDS = frozenset(
    "autoregressive iterated recursive recursion rollout rollouts step steps trajectory".split()
)
_ROLLOUT_PARTS = ("rollout", "multistep", "autoregress", "recursive")


class ForecastRecordError(ValueError):
    """A forecast file, row or header that the format refuses, with a stable ``code``."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def _speaks_of(name: str, words: frozenset[str], parts: tuple[str, ...]) -> bool:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()
    squashed = re.sub(r"[^a-z0-9&]", "", spaced)
    return bool(words & set(re.split(r"[^a-z0-9]+", spaced))) or any(p in squashed for p in parts)


def _refuse_name(name: str, where: str) -> None:
    if _speaks_of(name, _ACTION_WORDS, _ACTION_PARTS):
        raise ForecastRecordError(
            "action_field_refused",
            f"{where} {name!r}: a forecast has no action, position, weight, order, trade or P&L",
        )
    if _speaks_of(name, _ROLLOUT_WORDS, _ROLLOUT_PARTS):
        raise ForecastRecordError(
            "rollout_field_refused",
            f"{where} {name!r}: each horizon is one direct output, never a rollout",
        )


def _check_fields(
    payload: Any, required: tuple[str, ...], optional: tuple[str, ...], where: str
) -> None:
    if not isinstance(payload, Mapping):
        raise ForecastRecordError("row_invalid", f"{where} must be an object")
    extra = [str(key) for key in payload if key not in required and key not in optional]
    for name in extra:
        _refuse_name(name, f"{where} field")
    if extra:
        raise ForecastRecordError("unknown_field", f"{where} has unknown fields {sorted(extra)}")
    missing = [name for name in required if name not in payload]
    if missing:
        raise ForecastRecordError("missing_field", f"{where} lacks {missing}")


def parse_utc(text: Any, where: str = "time") -> datetime:
    """An aware datetime from ``YYYY-MM-DDTHH:MM:SSZ``, the only time form in this package."""
    if isinstance(text, str) and _TIME.fullmatch(text):
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            pass
    raise ForecastRecordError("time_invalid", f"{where}: {text!r} is not YYYY-MM-DDTHH:MM:SSZ")


def _check_name(value: Any, where: str) -> str:
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise ForecastRecordError("name_invalid", f"{where}: {value!r} is not a lower-case name")
    _refuse_name(value, where)
    return value


def _check_output_id(output_type: str, output_id: Any) -> None:
    known = isinstance(output_id, str) and (
        (output_type == "rank_score" and output_id == SCORE_ID)
        or (output_type == "quantile" and output_id in _QUANTILE_INDEX)
        or (output_type == "sample" and _SAMPLE_ID.fullmatch(output_id) is not None)
    )
    if not known:
        raise ForecastRecordError(
            "output_id_invalid", f"{output_id!r} is not an output id of {output_type}"
        )


@dataclass(frozen=True)
class ForecastRow:
    """One row. Every field is checked on construction."""

    as_of: str
    instrument: str
    target: str
    horizon: int
    output_type: str
    output_id: str
    value: float

    def __post_init__(self) -> None:
        parse_utc(self.as_of, "as_of")
        if not isinstance(self.instrument, str) or not _INSTRUMENT.fullmatch(self.instrument):
            raise ForecastRecordError(
                "instrument_invalid", f"{self.instrument!r} is not an instrument id"
            )
        _check_name(self.target, "target")
        if isinstance(self.horizon, bool) or not isinstance(self.horizon, int) or self.horizon < 1:
            raise ForecastRecordError(
                "horizon_invalid", f"{self.horizon!r} is not a positive whole number of sessions"
            )
        if self.output_type not in OUTPUT_TYPES:
            raise ForecastRecordError(
                "output_type_invalid", f"{self.output_type!r} is not one of {list(OUTPUT_TYPES)}"
            )
        _check_output_id(self.output_type, self.output_id)
        if isinstance(self.value, bool) or not isinstance(self.value, (int, float)):
            raise ForecastRecordError("value_invalid", f"{self.value!r} is not a number")
        try:
            value = float(self.value)
        except OverflowError:
            value = math.inf
        if not math.isfinite(value):
            raise ForecastRecordError("value_invalid", "a forecast value must be finite")
        object.__setattr__(self, "value", value + 0.0)  # -0.0 becomes 0.0

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> ForecastRow:
        """A row from an object with exactly the seven columns."""
        _check_fields(payload, COLUMNS, (), "row")
        return cls(**{name: payload[name] for name in COLUMNS})

    def as_dict(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in COLUMNS}


def _output_order(row: ForecastRow) -> int:
    if row.output_type == "quantile":
        return _QUANTILE_INDEX[row.output_id]
    return int(row.output_id) if row.output_type == "sample" else 0


def _row_key(row: ForecastRow) -> tuple[str, str, int, str, int]:
    """Instrument, target, horizon, output type, then the output id in its natural order."""
    return (row.instrument, row.target, row.horizon, row.output_type, _output_order(row))


def _check_group(key: tuple[str, str, int, str], rows: list[ForecastRow]) -> None:
    instrument, target, horizon, output_type = key
    where = f"{instrument}/{target}/h{horizon}/{output_type}"
    ids = [row.output_id for row in rows]
    if len(set(ids)) != len(ids):
        raise ForecastRecordError(
            "duplicate_output", f"{where}: one direct output per horizon, got a repeated output_id"
        )
    if output_type == "quantile":
        if tuple(ids) != QUANTILE_IDS:
            raise ForecastRecordError(
                "quantile_grid_incomplete", f"{where}: all {len(QUANTILE_IDS)} levels are required"
            )
        if any(b.value < a.value for a, b in zip(rows, rows[1:], strict=False)):
            raise ForecastRecordError(
                "quantile_crossing", f"{where}: values must not decrease with the level"
            )
    elif output_type == "sample" and ids != [str(index) for index in range(len(ids))]:
        raise ForecastRecordError(
            "sample_ids_not_contiguous", f"{where}: sample ids must be 0, 1, ... without a gap"
        )


def _line(payload: Mapping[str, Any]) -> str:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )


@dataclass(frozen=True)
class ForecastFile:
    """One producer's forecasts at one as-of time, validated and in canonical row order."""

    producer: str
    as_of: str
    rows: tuple[ForecastRow, ...]
    #: True for made-up data. Omitted from the bytes when False.
    synthetic: bool = False

    def __post_init__(self) -> None:
        _check_name(self.producer, "producer")
        parse_utc(self.as_of, "as_of")
        if not isinstance(self.synthetic, bool):
            raise ForecastRecordError("synthetic_invalid", "synthetic must be true or omitted")
        rows = tuple(sorted(self.rows, key=_row_key))
        if not rows:
            raise ForecastRecordError("no_rows", "a forecast file needs at least one row")
        groups: dict[tuple[str, str, int, str], list[ForecastRow]] = {}
        for row in rows:
            if row.as_of != self.as_of:
                raise ForecastRecordError(
                    "as_of_mismatch", f"a row is as of {row.as_of}, the file is as of {self.as_of}"
                )
            key = (row.instrument, row.target, row.horizon, row.output_type)
            groups.setdefault(key, []).append(row)
        for key, members in groups.items():
            _check_group(key, members)
        object.__setattr__(self, "rows", rows)

    def to_bytes(self) -> bytes:
        header: dict[str, Any] = {
            "as_of": self.as_of,
            "format": FORMAT,
            "producer": self.producer,
        }
        if self.synthetic:
            header["synthetic"] = True
        lines = [_line(header), *(_line(row.as_dict()) for row in self.rows)]
        return ("\n".join(lines) + "\n").encode("ascii")

    @property
    def fingerprint(self) -> str:
        """sha256 of the canonical bytes, computed on each read."""
        return hashlib.sha256(self.to_bytes()).hexdigest()

    def heads(self) -> tuple[tuple[str, int], ...]:
        """The (target, horizon) pairs in the file, sorted."""
        return tuple(sorted({(row.target, row.horizon) for row in self.rows}))

    def _outputs(self, target: str, horizon: int, output_type: str) -> dict[str, list[float]]:
        found: dict[str, list[float]] = {}
        for row in self.rows:
            if (row.target, row.horizon, row.output_type) == (target, horizon, output_type):
                found.setdefault(row.instrument, []).append(row.value)
        return found

    def rank_scores(self, target: str, horizon: int) -> dict[str, float]:
        """``{instrument: score}`` for one target and horizon."""
        found = self._outputs(target, horizon, "rank_score")
        return {name: values[0] for name, values in found.items()}

    def quantiles(self, target: str, horizon: int) -> dict[str, tuple[float, ...]]:
        """``{instrument: values}``, in the order of :data:`QUANTILE_LEVELS`."""
        found = self._outputs(target, horizon, "quantile")
        return {name: tuple(values) for name, values in found.items()}

    def samples(self, target: str, horizon: int) -> dict[str, tuple[float, ...]]:
        found = self._outputs(target, horizon, "sample")
        return {name: tuple(values) for name, values in found.items()}


def fingerprint(content: bytes | ForecastFile) -> str:
    """The sha256 fingerprint of a file or its bytes. Bytes are validated first, so a digest is
    never given to something that is not a forecast file."""
    forecast = content if isinstance(content, ForecastFile) else parse_forecast_bytes(content)
    return forecast.fingerprint


def _refuse_constant(text: str) -> float:
    raise ForecastRecordError("value_invalid", f"{text} is not a finite number")


def _loads(line: str, number: int) -> Any:
    try:
        return json.loads(line, parse_constant=_refuse_constant)
    except ForecastRecordError:
        raise
    except (ValueError, RecursionError):
        raise ForecastRecordError("not_json", f"line {number} is not JSON") from None


def parse_forecast_bytes(content: bytes) -> ForecastFile:
    """Validate canonical bytes and return the file; raise :class:`ForecastRecordError`."""
    try:
        text = content.decode("ascii")
    except UnicodeDecodeError:
        raise ForecastRecordError("not_canonical", "the file must be ASCII") from None
    lines = text.removesuffix("\n").split("\n")
    header = _loads(lines[0], 1)
    _check_fields(header, _HEADER_REQUIRED, _HEADER_OPTIONAL, "header")
    if header["format"] != FORMAT:
        raise ForecastRecordError("format_unknown", f"{header['format']!r} is not {FORMAT}")
    rows = []
    for number, line in enumerate(lines[1:], start=2):
        try:
            rows.append(ForecastRow.from_mapping(_loads(line, number)))
        except ForecastRecordError as error:
            raise ForecastRecordError(error.code, f"line {number}: {error.detail}") from None
    parsed = ForecastFile(
        producer=header["producer"],
        as_of=header["as_of"],
        rows=tuple(rows),
        synthetic=header.get("synthetic", False),
    )
    if parsed.to_bytes() != content:
        raise ForecastRecordError(
            "not_canonical", "valid content, but the bytes are not in canonical form"
        )
    return parsed


def read_forecast_file(path: str | Path) -> ForecastFile:
    return parse_forecast_bytes(Path(path).read_bytes())


def write_forecast_file(path: str | Path, forecast: ForecastFile) -> str:
    """Write a new file and return its fingerprint. An existing path is never overwritten
    (``FileExistsError``): a committed forecast does not change."""
    content = forecast.to_bytes()
    with Path(path).open("xb") as handle:
        handle.write(content)
    return hashlib.sha256(content).hexdigest()


def forecast_filename(producer: str, as_of: str) -> str:
    """``{producer}__{as_of without punctuation}.jsonl``: one name per producer and as-of."""
    _check_name(producer, "producer")
    parse_utc(as_of, "as_of")
    return f"{producer}__{as_of.replace('-', '').replace(':', '')}.jsonl"


def rank_score_rows(
    as_of: str, target: str, horizon: int, scores: Mapping[str, float]
) -> list[ForecastRow]:
    return [
        ForecastRow(as_of, name, target, horizon, "rank_score", SCORE_ID, scores[name])
        for name in sorted(scores)
    ]


def quantile_rows(
    as_of: str, target: str, horizon: int, quantiles: Mapping[str, Iterable[float]]
) -> list[ForecastRow]:
    """Rows from ``{instrument: 23 values}``, in the order of :data:`QUANTILE_LEVELS`."""
    rows = []
    for name in sorted(quantiles):
        values = tuple(quantiles[name])
        if len(values) != len(QUANTILE_IDS):
            raise ForecastRecordError(
                "quantile_grid_incomplete", f"{name}: {len(QUANTILE_IDS)} values are required"
            )
        rows.extend(
            ForecastRow(as_of, name, target, horizon, "quantile", output_id, value)
            for output_id, value in zip(QUANTILE_IDS, values, strict=True)
        )
    return rows
