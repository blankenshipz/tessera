"""The stage's output files, written from one replayed book.

``periods.json``, the two leg series, ``max_participation.json`` and ``trial_count.json`` are
written by ``tessera_trading.scoring`` as exactly the bytes core's scorer binds to.
``exclusions.json`` and ``run.json`` are this package's own, as canonical JSON.

Every file is built in memory before the first is written, so a refusal leaves nothing behind.

Turnover is half-sum, measured from the drifted book: one turn is a buy and a sell, so the plan's
``bps_per_turn`` is twice the spec's ``cost_bps_per_side``. A book replayed on another convention,
basis or cost is refused, because its turnover would be charged the wrong amount.
"""

from __future__ import annotations

import io
import json
import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, is_dataclass
from hashlib import sha256
from pathlib import Path
from typing import IO, Any

from tessera_trading.scoring import (
    PARTICIPATION_SERIES,
    traded_legs,
    trial_count_declaration,
    write_declaration_output,
    write_periods_output,
    write_series_output,
)
from tessera_trading.turnover import CostBasis, TurnoverConvention, required_bps_per_turn
from tessera_trading_book import legs_agree
from tessera_trading_book.cost import flat_cost

from .book_step import BookRun
from .errors import INVALID_PERIOD_COUNT, StrategyError
from .spec import StrategySpec, strategy_spec_digest, validate_date_not_sealed

INVALID_RETURNS_INPUTS = "invalid_returns_inputs"
BOOK_COST_MISMATCH = "book_cost_mismatch"

# What core's score request accepts (``attempt_ledger_api``).
MIN_PERIODS = 3
MAX_PERIODS = 10_000

RUN_FORMAT = "tessera-trading-strategy-run-v1"
EXCLUSIONS_FORMAT = "tessera-trading-strategy-exclusions-v1"
WEIGHT_BASIS = "trailing_dollar_volume"
TURNOVER_CONVENTION = TurnoverConvention.HALF_SUM
TURNOVER_BASIS = "drifted_pre_trade"

LEGS_BUYS = "legs_buys"
LEGS_SELLS = "legs_sells"
PERIODS_FILE = "periods.json"
LEGS_BUYS_FILE = "legs_buys.json"
LEGS_SELLS_FILE = "legs_sells.json"
MAX_PARTICIPATION_FILE = "max_participation.json"
TRIAL_COUNT_FILE = "trial_count.json"
EXCLUSIONS_FILE = "exclusions.json"
RUN_FILE = "run.json"
RISK_CONTROLS_FILE = "risk_controls.json"  # only of a run that configures any

_SHA256 = re.compile(r"[0-9a-f]{64}")


def _invalid(detail: str) -> StrategyError:
    return StrategyError(INVALID_RETURNS_INPUTS, detail)


def check_period_count(count: int) -> None:
    """Refuse a returns file core's scorer would not take."""
    if not MIN_PERIODS <= count <= MAX_PERIODS:
        raise StrategyError(
            INVALID_PERIOD_COUNT,
            f"a returns file needs {MIN_PERIODS} to {MAX_PERIODS} periods, not {count}",
        )


def bps_per_turn(spec: StrategySpec) -> float:
    """The ``scoring.bps_per_turn`` a plan must lock to charge the spec's cost per side."""
    return required_bps_per_turn(spec.cost_bps_per_side, CostBasis.PER_SIDE, TURNOVER_CONVENTION)


@dataclass(frozen=True)
class TrialCount:
    """What the stage declares it tried. ``name`` and ``rule_id`` are the plan's own, and
    ``configurations`` lists every configuration tried, the reported one included."""

    name: str
    rule_id: str
    stage_key: str
    configurations: Sequence[Any]


def _canonical(value: Any) -> bytes:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return text.encode("ascii")


def _bytes(write: Callable[[IO[bytes]], Any]) -> bytes:
    buffer = io.BytesIO()
    write(buffer)
    return buffer.getvalue()


def _legs(run: BookRun, spec: StrategySpec) -> tuple[list[float], list[float]]:
    """Each period's buys and sells. The orders are the change from the drifted book to the new
    one, so the names sold and the names bought stand for the two books."""
    buys, sells = [], []
    for item, record, cost in zip(run.periods, run.result.records, run.result.costs, strict=True):
        sold = {order.symbol: order.weight for order in record.orders if order.side == "sell"}
        bought = {order.symbol: order.weight for order in record.orders if order.side == "buy"}
        buy, sell = traded_legs(sold, bought)
        if not legs_agree(item.turnover, buy, sell, TURNOVER_CONVENTION):
            raise StrategyError(
                BOOK_COST_MISMATCH,
                f"turnover {item.turnover:g} in {item.period} is not half of what was bought "
                f"({buy:g}) and sold ({sell:g}); the book must use {TURNOVER_CONVENTION.value} "
                f"turnover on the {TURNOVER_BASIS} basis",
            )
        charged = flat_cost(item.turnover, TURNOVER_CONVENTION, spec.cost_bps_per_side)
        if not math.isclose(cost, charged, rel_tol=1e-9, abs_tol=1e-15):
            raise StrategyError(
                BOOK_COST_MISMATCH,
                f"the book was charged {cost:g} in {item.period}, but the spec's "
                f"{spec.cost_bps_per_side:g} bps per side is {charged:g}",
            )
        buys.append(buy)
        sells.append(sell)
    return buys, sells


def _exclusions(exclusions: Mapping[str, Iterable[Any]]) -> bytes:
    """Rows sorted within their kind. A kind with no rows is kept, so it reads as checked."""
    listed = {}
    for kind, items in exclusions.items():
        rows = [
            asdict(item) if is_dataclass(item) and not isinstance(item, type) else dict(item)
            for item in items
        ]
        listed[kind] = sorted(rows, key=_canonical)
    counts = {kind: len(rows) for kind, rows in listed.items()}
    return _canonical({"format": EXCLUSIONS_FORMAT, "counts": counts, "exclusions": listed})


def write_returns(
    run: BookRun,
    spec: StrategySpec,
    outputs_dir: str | Path,
    *,
    panel_digest: str,
    cut_ids: Iterable[str],
    trials: TrialCount,
    exclusions: Mapping[str, Iterable[Any]],
    unresolved_delistings: Mapping[str, Any],
    risk_controls: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Write the seven output files and return the sha256 of each by file name.

    ``exclusions`` maps a kind, such as ``labels`` or ``short_history``, to its rows: dataclasses
    or mappings of JSON values. ``run.json`` is written last and names the digests of the others.
    ``unresolved_delistings`` goes into ``run.json`` as given: it says how much of the return
    comes from ended names carried at their last price. ``risk_controls``, when given, is an
    eighth file, :data:`RISK_CONTROLS_FILE`.
    The book must have been replayed with ``BookLimits.capital_usd``, without which there is no
    participation to report.
    """
    check_period_count(len(run.periods))
    result = run.result
    periods = [item.period for item in run.periods]
    if periods != [record.period for record in result.records]:
        raise _invalid("the periods are not those of the replay's records")
    # The last fill is a session after the last forecast, so it can pass the spec's end date.
    validate_date_not_sealed(max(periods), spec.sealed_window_start)
    if result.max_participation is None:
        raise _invalid("the book was replayed without capital_usd, so it has no participation")
    cuts = [cut_ids] if isinstance(cut_ids, str) else sorted(set(cut_ids))
    if not cuts:
        raise _invalid("a run needs at least one cut id")
    for digest in (panel_digest, *cuts):
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            raise _invalid(f"{digest!r} is not a sha256 in lower-case hex")

    rows = [
        {"period": p.period, "gross_return": p.gross_return, "turnover": p.turnover}
        for p in run.periods
    ]
    if not all(math.isfinite(row["gross_return"]) for row in rows):
        raise _invalid("every gross return must be finite")
    buys, sells = _legs(run, spec)

    def series(name: str, values: Iterable[float]) -> bytes:
        points = [
            {"period": period, "value": value}
            for period, value in zip(periods, values, strict=True)
        ]
        return _bytes(lambda out: write_series_output(name, points, out))

    try:
        declaration = trial_count_declaration(
            name=trials.name,
            rule_id=trials.rule_id,
            stage_key=trials.stage_key,
            configurations=trials.configurations,
        )
        files = {
            PERIODS_FILE: _bytes(lambda out: write_periods_output(rows, out)),
            LEGS_BUYS_FILE: series(LEGS_BUYS, buys),
            LEGS_SELLS_FILE: series(LEGS_SELLS, sells),
            MAX_PARTICIPATION_FILE: series(PARTICIPATION_SERIES, result.max_participation),
            TRIAL_COUNT_FILE: _bytes(lambda out: write_declaration_output(declaration, out)),
            EXCLUSIONS_FILE: _exclusions(exclusions),
        }
    except (TypeError, ValueError) as error:
        raise _invalid(str(error)) from error
    if risk_controls is not None:
        files[RISK_CONTROLS_FILE] = _canonical(risk_controls)
    files[RUN_FILE] = _canonical(
        {
            "format": RUN_FORMAT,
            "spec_digest": strategy_spec_digest(spec),
            "panel_digest": panel_digest,
            "cut_ids": cuts,
            "weight_basis": WEIGHT_BASIS,
            "turnover_convention": TURNOVER_CONVENTION.value,
            "turnover_basis": TURNOVER_BASIS,
            "cost_bps_per_side": spec.cost_bps_per_side,
            "bps_per_turn": bps_per_turn(spec),
            "period_count": len(rows),
            "unresolved_delistings": dict(unresolved_delistings),
            "outputs": {name: sha256(data).hexdigest() for name, data in files.items()},
        }
    )

    directory = Path(outputs_dir)
    directory.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (directory / name).write_bytes(data)
    return {name: sha256(data).hexdigest() for name, data in files.items()}
