"""The tabular control of R1: the panel's two feature builders must agree exactly.

A model can only be blamed for a training/serving difference if both modes were fed the same
rows. This control compares ``build_batch`` (training) with ``build_single_date`` (serving) on
the same sessions, with no tolerance: same rows, keys, order, types and floats, bit for bit
(``-0.0`` is not ``0.0``). A disagreement says nothing about any model. It is a defect in the
data pipeline, to be fixed before a baseline is locked.

The ``sessions`` argument may be a subset and in any order: ``build_batch`` returns its sessions
in calendar order whatever order it was asked in, so the result is the same. It refuses unknown
and repeated sessions, and those refusals pass through.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from tessera_trading_panel import Panel, PanelRefused
from tessera_trading_panel.features import FeatureRow, build_batch, build_single_date

from .spec import ParityRefused

OK = "ok"
PIPELINE_DEFECT = "pipeline_defect"
PIPELINE_DEFECT_ACTION = "pipeline_defect_fix_before_baseline_lock"
ABSENT = "<absent>"


@dataclass(frozen=True)
class TabularMismatch:
    """One difference. ``batch`` and ``single`` are ``repr`` text, or ``<absent>``; ``index`` is
    the row's position in the batch, or in the single-date rows if the batch lacks the row."""

    code: str
    session: str
    batch: str
    single: str
    entity: str | None = None
    index: int | None = None
    field: str | None = None


@dataclass(frozen=True)
class TabularControlResult:
    """``rows_compared`` counts rows present on both sides. ``batch_digest`` is the sha256 of the
    batch output as JSON, with its row and key order kept."""

    sessions_checked: tuple[str, ...]
    rows_compared: int
    mismatches: tuple[TabularMismatch, ...]
    batch_digest: str

    @property
    def agreed(self) -> bool:
        return not self.mismatches

    @property
    def classification(self) -> str:
        """``ok`` or ``pipeline_defect``; never a verdict on a model."""
        return OK if self.agreed else PIPELINE_DEFECT

    @property
    def action(self) -> str | None:
        return None if self.agreed else PIPELINE_DEFECT_ACTION


def tabular_control(
    panel: Panel, sessions: Iterable[str] | None = None, **builder_kwargs: Any
) -> TabularControlResult:
    """Compare the two builders on ``sessions`` (default: all). ``builder_kwargs`` go to both.

    Refuses with ``nothing_compared`` when neither builder gives a row, since agreement would
    then be empty."""
    asked = panel.sessions if sessions is None else tuple(sessions)
    fields = builder_kwargs.get("fields")
    if isinstance(fields, Iterator):  # both builders must be able to read it
        builder_kwargs["fields"] = tuple(fields)
    batch = build_batch(panel, asked, **builder_kwargs)
    expected = tuple(sorted(asked, key=panel.index))

    mismatches: list[TabularMismatch] = []
    if tuple(batch) != expected:
        mismatches.append(
            TabularMismatch("session_keys_differ", "*", repr(tuple(batch)), repr(expected))
        )
    compared = 0
    for session in expected:
        try:
            single = build_single_date(panel, session, **builder_kwargs)
        except PanelRefused as refused:  # the batch did not refuse this session
            mismatches.append(TabularMismatch("single_refused", session, "built", repr(refused)))
            continue
        both, found = _compare_session(session, batch.get(session, []), single)
        compared += both
        mismatches += found
    if not compared and not mismatches:
        raise ParityRefused("nothing_compared", "the builders give no rows for these sessions")
    return TabularControlResult(expected, compared, tuple(mismatches), _digest(batch))


def _digest(batch: Mapping[str, Sequence[FeatureRow]]) -> str:
    return hashlib.sha256(json.dumps(batch, separators=(",", ":")).encode("ascii")).hexdigest()


def _keyed(rows: Sequence[FeatureRow]) -> dict[tuple[str, int], tuple[int, FeatureRow]]:
    """Rows by entity and occurrence, so one dropped row does not misalign the rest."""
    seen: Counter[str] = Counter()
    out = {}
    for index, row in enumerate(rows):
        entity = str(row.get("entity"))
        out[entity, seen[entity]] = (index, row)
        seen[entity] += 1
    return out


def _compare_session(
    session: str, batch: Sequence[FeatureRow], single: Sequence[FeatureRow]
) -> tuple[int, list[TabularMismatch]]:
    left, right = _keyed(batch), _keyed(single)
    found: list[TabularMismatch] = []
    for key, (index, row) in left.items():
        entity = key[0]
        if key not in right:
            found.append(
                TabularMismatch("row_missing_in_single", session, repr(row), ABSENT, entity, index)
            )
            continue
        other = right[key][1]
        # repr separates -0.0 from 0.0 and 1 from 1.0, and round-trips every float.
        for field in dict.fromkeys((*row, *other)):
            a = repr(row[field]) if field in row else ABSENT
            b = repr(other[field]) if field in other else ABSENT
            if a != b:
                code = (
                    "field_missing_in_batch"
                    if field not in row
                    else "field_missing_in_single"
                    if field not in other
                    else "value_differs"
                )
                found.append(TabularMismatch(code, session, a, b, entity, index, field))
        if row.keys() == other.keys() and list(row) != list(other):
            found.append(
                TabularMismatch(
                    "field_order_differs",
                    session,
                    repr(list(row)),
                    repr(list(other)),
                    entity,
                    index,
                )
            )
    for key, (index, row) in right.items():
        if key not in left:
            found.append(
                TabularMismatch("row_missing_in_batch", session, ABSENT, repr(row), key[0], index)
            )
    shared_left = [key for key in left if key in right]
    shared_right = [key for key in right if key in left]
    if shared_left != shared_right:
        found.append(
            TabularMismatch(
                "row_order_differs",
                session,
                repr([key[0] for key in shared_left]),
                repr([key[0] for key in shared_right]),
            )
        )
    return len(shared_left), found
