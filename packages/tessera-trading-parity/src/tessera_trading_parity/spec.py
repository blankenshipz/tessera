"""The parity spec: the tolerances a parity check is judged against, pinned by digest.

Every tolerance is required and has no default, so nobody passes a check against a number they
did not state. A pinned file stores ``{"spec": {...}, "digest": "<sha256>"}``, where the digest
covers the spec's canonical JSON; loading it recomputes the digest and refuses a mismatch.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any


class ParityRefused(ValueError):  # noqa: N818 - condition name
    """Something this package will not check. ``code`` names the reason."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True)
class ParitySpec:
    """``max_abs_difference`` bounds each forecast's absolute training/serving difference;
    ``max_flip_count`` bounds how many decisions may flip (0 is the expected value)."""

    spec_id: str
    max_abs_difference: float
    max_flip_count: int

    def __post_init__(self) -> None:
        if not isinstance(self.spec_id, str) or not self.spec_id.strip():
            raise ParityRefused("spec_invalid", "spec_id must be a non-empty string")
        object.__setattr__(self, "max_abs_difference", _tolerance(self.max_abs_difference))
        flips = self.max_flip_count
        if isinstance(flips, bool) or not isinstance(flips, int) or flips < 0:
            raise ParityRefused("spec_invalid", "max_flip_count must be an integer of at least 0")


_FIELDS = tuple(field.name for field in fields(ParitySpec))


def _tolerance(value: Any) -> float:
    if not isinstance(value, bool) and isinstance(value, int | float):
        try:
            number = float(value)
        except OverflowError:
            number = math.inf
        if math.isfinite(number) and number >= 0:
            return number + 0.0  # -0.0 becomes 0.0, so equal specs have equal digests
    raise ParityRefused("spec_invalid", "max_abs_difference must be a finite number of at least 0")


def canonical_bytes(payload: Any) -> bytes:
    """Sorted keys, compact separators, ASCII, no NaN or infinity."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(
        "ascii"
    )


def spec_digest(spec: ParitySpec) -> str:
    """sha256 hex of the spec's canonical JSON."""
    return hashlib.sha256(canonical_bytes(asdict(spec))).hexdigest()


def load_spec(source: str | Path | Mapping[str, Any]) -> ParitySpec:
    """Validate a spec given as a mapping or as the path of a JSON file."""
    payload = _mapping(source)
    unknown = sorted(str(key) for key in payload if key not in _FIELDS)
    if unknown:
        raise ParityRefused("spec_field_unknown", ", ".join(unknown))
    if "spec_id" not in payload:
        raise ParityRefused("spec_invalid", "spec_id is missing")
    missing = [name for name in _FIELDS if name not in payload]
    if missing:
        raise ParityRefused("spec_tolerance_missing", ", ".join(missing))
    return ParitySpec(**payload)


def dump_pinned_spec(spec: ParitySpec) -> bytes:
    """The pinned file's bytes: the spec with its digest."""
    return canonical_bytes({"spec": asdict(spec), "digest": spec_digest(spec)}) + b"\n"


def write_spec(spec: ParitySpec, path: str | Path) -> str:
    """Write the pinned spec to a new file and return its digest. Never overwrites."""
    try:
        with Path(path).open("xb") as handle:
            handle.write(dump_pinned_spec(spec))
    except FileExistsError:
        raise ParityRefused("output_exists", f"{path} is not overwritten") from None
    except OSError as error:
        raise ParityRefused("output_unwritable", f"{path}: {error.strerror}") from None
    return spec_digest(spec)


def load_pinned_spec(source: str | Path | Mapping[str, Any]) -> ParitySpec:
    """Validate a pinned spec and check that its digest is the spec's own."""
    payload = _mapping(source)
    if set(payload) != {"spec", "digest"} or not isinstance(payload["spec"], Mapping):
        raise ParityRefused("spec_invalid", "a pinned spec holds exactly a spec object and digest")
    spec = load_spec(payload["spec"])
    if payload["digest"] != spec_digest(spec):
        raise ParityRefused("spec_digest_mismatch", "the spec is not the one that was pinned")
    return spec


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ParityRefused("spec_invalid", "a key appears twice")
    return found


def _mapping(source: str | Path | Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(source, Mapping):
        return source
    try:
        content = Path(source).read_bytes()
    except OSError as error:
        raise ParityRefused("spec_unreadable", f"{source}: {error.strerror}") from None
    try:
        payload = json.loads(content, object_pairs_hook=_unique)
    except ParityRefused:
        raise
    except ValueError:
        raise ParityRefused("spec_invalid", f"{source} is not JSON") from None
    if not isinstance(payload, dict):
        raise ParityRefused("spec_invalid", f"{source} is not a JSON object")
    return payload
