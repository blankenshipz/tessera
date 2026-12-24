"""The strategy's rows and book in the shapes tessera-trading-snapshot reads.

**Inputs.** A snapshot names an input by one text, but a dated row is keyed by entity, field and
dimension. :func:`snapshot_entity` joins the three, so two fields of an entity stay apart. A
retraction becomes the ``known_to`` of the vintage it withdraws. Only finite numbers can be
frozen: select the numeric fields with ``fields``. A selected value that is not a number is
refused, never dropped, once it is visible at the cut. Rows not yet known then do not matter.

**Periods.** A period is a fill session on which the book planned, in fractions of net asset value:

* ``planned``: the plan's target weights;
* ``actual``: the weights held after the guard and the fills. A replay fills every order in full,
  so here planned and actual differ only where the guard cut the plan;
* ``realized_return``: what ``actual`` earned, before costs, from this open to the next session's.

Sessions between plans have nothing planned and are left out. The predicted return and the
ensemble's disagreement are the caller's: rank scores are not returns, and none is made up here.

The snapshot package is optional and imported only when called. Its refusals, like the panel's,
pass through with their own codes.
"""

from __future__ import annotations

import itertools
from collections.abc import Collection, Iterable, Mapping
from datetime import datetime
from types import ModuleType
from typing import Any

from tessera_trading_panel import PanelRefused, PitRow, as_of_view

from .book_step import BookRun
from .errors import OPTIONAL_PACKAGE_ABSENT, StrategyError

INVALID_SNAPSHOT_INPUTS = "invalid_snapshot_inputs"

# A BookRun is always a replay with simulated fills, never live evidence.
EVIDENCE_CLASS = "replay"


def _snapshot() -> ModuleType:
    try:
        import tessera_trading_snapshot
    except ModuleNotFoundError as error:
        if error.name != "tessera_trading_snapshot":
            raise  # installed but broken
        raise StrategyError(
            OPTIONAL_PACKAGE_ABSENT, "tessera-trading-snapshot is not installed"
        ) from error
    return tessera_trading_snapshot


# -- inputs --------------------------------------------------------------------------------


def snapshot_entity(entity: str, field: str, dimension: str = "") -> str:
    """``entity/field/dimension``. A ``/`` inside a part is written ``%2F`` and a ``%`` is
    written ``%25``, so different keys never give the same text."""
    return "/".join(
        part.replace("%", "%25").replace("/", "%2F") for part in (entity, field, dimension)
    )


def snapshot_rows(
    rows: Iterable[Any],
    *,
    as_of: str | datetime,
    cut_time: str | datetime | None = None,
    fields: Collection[str] | None = None,
) -> list[dict[str, Any]]:
    """The vintage rows known at the cut, in the form ``freeze`` takes. ``rows`` are all releases
    of a cut, in any form ``PitRow.of`` reads."""
    if isinstance(fields, str):
        raise StrategyError(INVALID_SNAPSHOT_INPUTS, "fields must be a collection of names")
    cut = as_of_view((), as_of if cut_time is None else cut_time).decision_time
    by_key: dict[tuple[str, str, str, str], list[PitRow]] = {}
    for item in rows:
        row = PitRow.of(item)
        if row.known <= cut and (fields is None or row.field in fields):
            by_key.setdefault(row.key, []).append(row)

    found: list[dict[str, Any]] = []
    for key in sorted(by_key):
        found += _vintages(by_key[key])
    return found


def _vintages(releases: list[PitRow]) -> list[dict[str, Any]]:
    """One input's releases, oldest first, each withdrawn value closed by its ``known_to``."""
    out: list[dict[str, Any]] = []
    previous: PitRow | None = None
    for row in sorted(releases, key=lambda row: row.order):
        if row == previous:
            continue  # the same row in two cuts
        if (
            previous is not None
            and row.retracted != previous.retracted
            and (row.known, row.release) == (previous.known, previous.release)
        ):
            raise PanelRefused(
                "release_ambiguous",
                f"{row.key} is both given and retracted at {row.known_at} by one release",
            )
        previous = row
        if row.retracted:
            # Values published at this very instant were never visible.
            while out and out[-1]["known_at"] == row.known_at:
                out.pop()
            if out:
                out[-1].setdefault("known_to", row.known_at)
            continue
        out.append(
            {
                "entity": snapshot_entity(row.entity, row.field, row.dimension),
                "event_time": row.event_time,
                "known_at": row.known_at,
                "release": row.release,
                "value": row.value,
            }
        )
    return out


def freeze_rows(
    rows: Iterable[Any],
    *,
    as_of: str | datetime,
    cut_time: str | datetime | None = None,
    delays: Mapping[str, float] | None = None,
    fields: Collection[str] | None = None,
) -> dict[str, Any]:
    """The frozen snapshot of the rows. ``delays`` is keyed by :func:`snapshot_entity`."""
    snapshot = _snapshot()
    vintages = snapshot_rows(rows, as_of=as_of, cut_time=cut_time, fields=fields)
    return snapshot.freeze(vintages, as_of=as_of, cut_time=cut_time, delays=delays)


# -- periods -------------------------------------------------------------------------------


def margin_periods(run: BookRun, *, synthetic: bool) -> list[dict[str, Any]]:
    """The planned and the actual weights of every period with a plan. ``synthetic`` says whether
    the prices were made up, which the run itself does not record."""
    return [
        {
            "period": record.period,
            "planned": dict(record.plan.target_weights),
            "actual": dict(held),
            "evidence_class": EVIDENCE_CLASS,
            "synthetic": synthetic,
        }
        for record, held in zip(run.result.records, run.result.weights, strict=True)
        if record.plan is not None
    ]


def gap_periods(
    run: BookRun,
    predicted_returns: Mapping[str, float],
    disagreement: Mapping[str, float],
    *,
    synthetic: bool,
) -> list[dict[str, Any]]:
    """The :func:`margin_periods` whose return is known, with the three numbers of the gap.

    Both mappings are keyed by the fill session, not the forecast's. ``predicted_returns`` is for
    the same span as ``realized_return``: this open to the next session's, before costs. The last
    session of a run has no next open, so it is left out and needs no numbers."""
    planned = margin_periods(run, synthetic=synthetic)
    sessions = [record.period for record in run.result.records]
    # A period's gross return was earned by the book held into it, so by the period before.
    realized = {
        held: earned
        for (held, _), earned in zip(
            itertools.pairwise(sessions), run.result.gross_returns[1:], strict=True
        )
    }
    rows = [row for row in planned if row["period"] in realized]
    given = {"predicted_return": predicted_returns, "disagreement": disagreement}
    for name, values in given.items():
        if unknown := sorted(set(values) - {row["period"] for row in planned}):
            raise StrategyError(
                INVALID_SNAPSHOT_INPUTS,
                f"{name} is given for {unknown[0]!r}, which is not a fill session with a plan",
            )
        if missing := [row["period"] for row in rows if row["period"] not in values]:
            raise StrategyError(INVALID_SNAPSHOT_INPUTS, f"{name} is missing for {missing[0]}")
    return [
        {
            **row,
            "realized_return": realized[row["period"]],
            **{name: values[row["period"]] for name, values in given.items()},
        }
        for row in rows
    ]


def run_margin_proposal(run: BookRun, *, synthetic: bool, **policy: Any) -> dict[str, Any]:
    """The snapshot package's ``propose_margin`` over the run, with its settings in ``policy``."""
    return _snapshot().propose_margin(margin_periods(run, synthetic=synthetic), **policy)


def run_exploitation_gap(
    run: BookRun,
    predicted_returns: Mapping[str, float],
    disagreement: Mapping[str, float],
    *,
    synthetic: bool,
    **policy: Any,
) -> dict[str, Any]:
    """The snapshot package's ``exploitation_gap`` over the run, with its settings in ``policy``."""
    snapshot = _snapshot()
    periods = gap_periods(run, predicted_returns, disagreement, synthetic=synthetic)
    return snapshot.exploitation_gap(periods, **policy)
