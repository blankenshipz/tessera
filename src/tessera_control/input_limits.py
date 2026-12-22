"""Operator-configurable limits on the inputs of a campaign stage and on cut exports.

Three settings, read from the environment of each Tessera process when it starts (the
module-level bounds that use them are snapshots taken at import, like the chunked-snapshot bounds
of ``artifact_limits``). Unset, every limit, message and spec digest is what it always was. A
malformed value, or one outside its range, stops the process with an error naming the variable
and the range.

* ``TESSERA_MAX_INLINE_SNAPSHOT_BYTES``: the most bytes one snapshot may hold inline
  (``snapshot_files``). A dated-rows cut is admitted only from an inline snapshot, so this is
  what bounds a cut used as a stage input.
* ``TESSERA_MAX_CUT_EXPORT_BYTES``: the most bytes one cut export may return. It may not exceed
  the inline limit: such an export could never become an input.
* ``TESSERA_MAX_STAGE_DATA_INPUTS``: data inputs per v2 campaign stage. A composition takes one
  source more (the stage's code input, ADR 0121).

None may be lowered below its default. Retained snapshots and stored specs are checked against
these limits again when they are read, so a lower value would refuse data that every earlier
release accepted. For the same reason, do not lower a raised value while something retained still
needs it.
"""

from __future__ import annotations

import functools
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

MiB = 1024 * 1024

ENV_MAX_CUT_EXPORT = "TESSERA_MAX_CUT_EXPORT_BYTES"
ENV_MAX_INLINE_SNAPSHOT = "TESSERA_MAX_INLINE_SNAPSHOT_BYTES"
ENV_MAX_STAGE_DATA_INPUTS = "TESSERA_MAX_STAGE_DATA_INPUTS"

DEFAULT_MAX_CUT_EXPORT_BYTES = 16 * MiB
DEFAULT_MAX_INLINE_SNAPSHOT_BYTES = 16 * MiB
DEFAULT_MAX_STAGE_DATA_INPUTS = 8

# Inline files are single SQLite BLOBs that control reads whole, and admission parses every row of
# a dated-rows cut in memory (about ten times the file). 256 MiB stays well under SQLite's 1 GB
# value limit and is the most an ordinary control host can parse.
ABSOLUTE_MAX_INLINE_SNAPSHOT_BYTES = 256 * MiB
ABSOLUTE_MAX_CUT_EXPORT_BYTES = ABSOLUTE_MAX_INLINE_SNAPSHOT_BYTES
# Eight stages at this bound use the whole campaign's 512 input edges (MAX_INPUT_EDGES_V2).
ABSOLUTE_MAX_STAGE_DATA_INPUTS = 64


class InputLimitError(ValueError):
    """A configured input limit is malformed or out of range."""


def _check(name: str, value: Any, low: int, high: int, unit: str) -> None:
    if type(value) is not int or not low <= value <= high:
        raise InputLimitError(f"{name} must lie between {low} and {high} {unit}.")


@dataclass(frozen=True)
class InputLimits:
    max_cut_export_bytes: int = DEFAULT_MAX_CUT_EXPORT_BYTES
    max_inline_snapshot_bytes: int = DEFAULT_MAX_INLINE_SNAPSHOT_BYTES
    max_stage_data_inputs: int = DEFAULT_MAX_STAGE_DATA_INPUTS

    def __post_init__(self) -> None:
        _check(
            ENV_MAX_CUT_EXPORT,
            self.max_cut_export_bytes,
            DEFAULT_MAX_CUT_EXPORT_BYTES,
            ABSOLUTE_MAX_CUT_EXPORT_BYTES,
            "bytes",
        )
        _check(
            ENV_MAX_INLINE_SNAPSHOT,
            self.max_inline_snapshot_bytes,
            DEFAULT_MAX_INLINE_SNAPSHOT_BYTES,
            ABSOLUTE_MAX_INLINE_SNAPSHOT_BYTES,
            "bytes",
        )
        _check(
            ENV_MAX_STAGE_DATA_INPUTS,
            self.max_stage_data_inputs,
            DEFAULT_MAX_STAGE_DATA_INPUTS,
            ABSOLUTE_MAX_STAGE_DATA_INPUTS,
            "inputs",
        )
        if self.max_cut_export_bytes > self.max_inline_snapshot_bytes:
            raise InputLimitError(
                f"{ENV_MAX_CUT_EXPORT} ({self.max_cut_export_bytes}) must not exceed "
                f"{ENV_MAX_INLINE_SNAPSHOT} ({self.max_inline_snapshot_bytes}): a larger export "
                "could not be adopted as an inline snapshot."
            )


def _read(environ: Mapping[str, str], name: str, default: int, unit: str) -> int:
    raw = environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        raise InputLimitError(f"{name} must be a whole number of {unit}.") from None


def input_limits(environ: Mapping[str, str] | None = None) -> InputLimits:
    """The effective limits: defaults, overridden by the operator's environment."""
    env = os.environ if environ is None else environ
    return InputLimits(
        max_cut_export_bytes=_read(env, ENV_MAX_CUT_EXPORT, DEFAULT_MAX_CUT_EXPORT_BYTES, "bytes"),
        max_inline_snapshot_bytes=_read(
            env, ENV_MAX_INLINE_SNAPSHOT, DEFAULT_MAX_INLINE_SNAPSHOT_BYTES, "bytes"
        ),
        max_stage_data_inputs=_read(
            env, ENV_MAX_STAGE_DATA_INPUTS, DEFAULT_MAX_STAGE_DATA_INPUTS, "inputs"
        ),
    )


@functools.lru_cache(maxsize=1)
def operator_input_limits() -> InputLimits:
    """The process-wide limits, read from the environment once."""
    return input_limits()


def inline_limit_note(limit: int) -> str:
    """The limit in force and its setting, to append to a refusal; empty at the default."""
    if limit == DEFAULT_MAX_INLINE_SNAPSHOT_BYTES:
        return ""
    return f" (limit {limit} bytes, {ENV_MAX_INLINE_SNAPSHOT})"


def check_input_count(count: int, limit: int, default: int, noun: str) -> None:
    """Refuse a pydantic list longer than ``limit``, inside a validator.

    The field's static ``max_length`` is the absolute ceiling, so the configured limit is applied
    here. At the default it is pydantic's own ``too_long`` error, exactly as a static bound gave;
    otherwise the message names the limit and the setting.
    """
    if count <= limit:
        return
    if limit == default:
        from pydantic_core import PydanticKnownError

        raise PydanticKnownError(
            "too_long", {"field_type": "List", "max_length": limit, "actual_length": count}
        )
    raise ValueError(f"at most {limit} {noun} ({ENV_MAX_STAGE_DATA_INPUTS}), not {count}")
