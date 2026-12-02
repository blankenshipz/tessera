"""Point-in-time availability for dataset snapshot declarations (ADR 0192).

``available_at`` is the earliest UTC instant the bytes or a named feature could
have been known. It is optional and omitted from dumps when absent so existing
declarations keep their shape and digest. Admission (submit, approve, delegated
approve, standing start) refuses a campaign whose ``as_of`` is earlier than a
dataset snapshot input's ``available_at`` (``check_spec_availability``).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Annotated, Any

from pydantic import StringConstraints

from .store import Conflict

AVAILABLE_AT_PATTERN = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$"
AvailableAt = Annotated[str, StringConstraints(pattern=AVAILABLE_AT_PATTERN)]


def parse_available_at(value: str | None) -> datetime | None:
    """The UTC instant of an ``available_at`` text, or None when absent."""
    if value is None:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        raise ValueError("available_at must be a real UTC time like 2026-12-01T09:00:00Z") from None


def check_available_at(
    available_at: str | None,
    as_of: str,
    *,
    name: str = "feature",
) -> None:
    """Refuse a feature or snapshot used before it was available."""
    instant = parse_available_at(available_at)
    cutoff = parse_available_at(as_of)
    if cutoff is None:
        raise ValueError("as_of must be a real UTC time like 2026-12-01T09:00:00Z")
    if instant is not None and instant > cutoff:
        raise ValueError(f"{name} used before it was available")


def check_features_available(features: Iterable[Any], as_of: str) -> None:
    """Refuse any feature or declaration used before its ``available_at``.

    Each item is a ``(name, available_at)`` pair, a mapping, or an object with
    optional ``available_at`` and ``name`` attributes. Items with no
    ``available_at`` are allowed (unknown is not treated as a future time).
    """
    for item in features:
        name, available_at = _feature_available_at(item)
        check_available_at(available_at, as_of, name=name)


def _feature_available_at(item: Any) -> tuple[str, str | None]:
    if isinstance(item, tuple) and len(item) == 2:
        name, available_at = item
        return (str(name), available_at)
    if isinstance(item, Mapping):
        raw_name = item.get("name") or item.get("id") or "feature"
        return (str(raw_name), item.get("available_at"))
    raw_name = getattr(item, "name", None) or getattr(item, "id", None) or "feature"
    return (str(raw_name), getattr(item, "available_at", None))


# -- admission: the as-of check on a campaign's dataset snapshot inputs (ADR 0192) ---------

INPUT_NOT_YET_AVAILABLE = "input_not_yet_available"
AS_OF_REQUIRED = "as_of_required"
AVAILABLE_AT_REQUIRED = "available_at_required"
LOOKAHEAD_CHECK = "lookahead_reidentification"


class AvailabilityRefused(Conflict, ValueError):  # noqa: N818 - matches Conflict naming
    """A spec uses an input before its ``available_at`` (409 at the API).

    ``code`` is stable; the message names the input."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        super().__init__(f"{code}: {detail}")


def snapshot_available_at(connection, snapshot_id: str) -> str | None:
    """The retained dataset snapshot's declared ``available_at``, or None.

    Availability is snapshot-level: one instant for the whole snapshot. Point-in-time data
    with per-row availability is cut into one snapshot per walk-forward fold, each declared
    with the instant its last row became known."""
    import json

    row = connection.execute(
        "SELECT content FROM snapshot_files WHERE snapshot_id=? AND "
        "relative_path='dataset-manifest.json'",
        (snapshot_id,),
    ).fetchone()
    if row is None:
        return None
    raw = row[0]
    try:
        value = json.loads(raw if isinstance(raw, str) else bytes(raw))
    except (TypeError, ValueError):
        return None
    available_at = value.get("available_at") if isinstance(value, dict) else None
    return available_at if isinstance(available_at, str) else None


def _snapshot_inputs(spec: Any) -> list[Any]:
    from .campaign_models import SnapshotSource

    return [
        item
        for stage in getattr(spec, "stages", ())
        for item in getattr(stage, "inputs", ()) or ()
        if isinstance(item, SnapshotSource)
    ]


def check_spec_availability(connection, spec: Any, required_checks: Iterable[str] = ()) -> None:
    """Refuse a spec that uses a dataset snapshot before it was available.

    With an ``as_of`` on the spec, every snapshot input whose declaration carries an
    ``available_at`` later than ``as_of`` is refused. A pinned module that requires the
    ``lookahead_reidentification`` check narrows this: the spec must carry ``as_of`` and
    every snapshot input must declare ``available_at`` (unknown is refused, not allowed).
    Without ``as_of`` and without such a module, nothing changes."""
    as_of = getattr(spec, "as_of", None)
    strict = LOOKAHEAD_CHECK in set(required_checks)
    if as_of is None:
        if strict:
            raise AvailabilityRefused(AS_OF_REQUIRED, "the pinned module requires as_of")
        return
    for item in _snapshot_inputs(spec):
        available_at = snapshot_available_at(connection, item.snapshot_id)
        if available_at is None:
            if strict:
                raise AvailabilityRefused(
                    AVAILABLE_AT_REQUIRED, f"input {item.name!r} declares no available_at"
                )
            continue
        try:
            check_available_at(available_at, as_of, name=f"input {item.name!r}")
        except ValueError:
            raise AvailabilityRefused(
                INPUT_NOT_YET_AVAILABLE,
                f"input {item.name!r} is available at {available_at}, after as_of {as_of}",
            ) from None
