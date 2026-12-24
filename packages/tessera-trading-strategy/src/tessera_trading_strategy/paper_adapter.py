"""Paper trading of the book's plans through the tournament's action boundary. Sends nothing.

**Clock.** A plan made on the forecast of session *t* fills at the open of the next exchange
session. The book (``tessera-trading-book``) keys a plan by its fill session and gives that as its
``decision_date``, but the tournament wants the day of the decision and refuses opens that are not
after it. So the caller names *t*, the fill session comes from the exchange calendar, and the
tournament is given the plan with ``decision_date`` = *t*. A plan for another period, or on a
forecast not made before the fill open, is refused.

**Prices** are the backtest's adjusted open tape (:mod:`.price_tape`), so positions are in tape
units, not shares; positions times tape values, and cash, are in dollars. The decision price is
the name's latest tape value up to *t*. A book keeps the tape values it was last marked at, and a
tape that no longer has them (it starts elsewhere, or an old event was corrected) is refused.

**Limits.** The capital cap comes only from the operator's config file. The tournament refuses a
plan that names one, checks the kill switch, and reads the model's gate score and holdout claim
from core's records. ``execute`` authorises again itself: an earlier authorisation is never taken
as proof. Records labelled with any evidence class but the tournament's paper one are refused.

A held name that was delisted has no open to sell at, so the tournament refuses the step
(``price_missing``).

The tournament is ``tessera-trading-tournament``, which is optional and imported only when used.
"""

from __future__ import annotations

import importlib
import json
import math
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from tessera_trading_historicaldata.sessions import (
    CALENDAR_END,
    CalendarRangeError,
    sessions_between,
)

from .book_step import check_forecast_before_fill
from .errors import (
    NON_SESSION_ROW,
    OPTIONAL_PACKAGE_ABSENT,
    OUT_OF_CALENDAR_RANGE,
    StrategyError,
)
from .price_tape import OpenTape
from .spec import _unique

PAPER_INPUT_INVALID = "paper_input_invalid"
LIVE_EVIDENCE_REFUSED = "live_evidence_refused"
EVIDENCE_CLASS_INVALID = "evidence_class_invalid"
PLAN_PERIOD_MISMATCH = "plan_period_mismatch"
BOOK_NOT_BEFORE_FILL = "book_not_before_fill"
TAPE_REBASED = "tape_rebased"
PAPER_CHAIN_BROKEN = "paper_chain_broken"
CORE_RECORDS_UNAVAILABLE = "core_records_unavailable"

TAPE_FORMAT = "tessera-trading-strategy-open-tape-v1"
EXECUTION_FORMAT = "tessera-trading-strategy-paper-execution-v1"
PRICE_SOURCE = "adjusted_open_tape"
_TOURNAMENT = "tessera_trading_tournament"
_LONGEST_CLOSURE = timedelta(days=10)

Tape = Mapping[str, Mapping[str, float]]


def _bad(detail: str) -> StrategyError:
    return StrategyError(PAPER_INPUT_INVALID, detail)


def _tournament(module: str) -> Any:
    try:
        return importlib.import_module(f"{_TOURNAMENT}.{module}")
    except ModuleNotFoundError as error:
        if (error.name or "").partition(".")[0] != _TOURNAMENT:
            raise
        raise StrategyError(
            OPTIONAL_PACKAGE_ABSENT, "paper trading needs tessera-trading-tournament"
        ) from error


@contextmanager
def _tournament_refusals() -> Iterator[None]:
    """The tournament's refusals under this package's type, with their own codes."""
    refused = _tournament("records").TournamentRefused
    try:
        yield
    except refused as error:
        raise StrategyError(error.code, error.detail) from error


def _check_evidence(value: Any, where: str) -> None:
    if value == "live":
        raise StrategyError(LIVE_EVIDENCE_REFUSED, f"{where}: paper records are not live evidence")
    if value is not None and value != _tournament("records").EVIDENCE_CLASS:
        raise StrategyError(EVIDENCE_CLASS_INVALID, f"{where}: {value!r} is not the paper class")


def _number(value: Any, name: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise _bad(f"{name} must be a finite number")
    return float(value)


def fill_session(forecast_session: str) -> str:
    """The exchange session after ``forecast_session``, which must be a session itself."""
    try:
        first = date.fromisoformat(forecast_session)
        last = min(first + _LONGEST_CLOSURE, CALENDAR_END)
        found = [day.isoformat() for day in sessions_between(forecast_session, max(first, last))]
    except CalendarRangeError as error:
        raise StrategyError(OUT_OF_CALENDAR_RANGE, str(error)) from error
    except (TypeError, ValueError) as error:
        raise _bad(f"{forecast_session!r} is not a YYYY-MM-DD session date") from error
    if not found or found[0] != forecast_session:
        raise StrategyError(NON_SESSION_ROW, f"{forecast_session} is not an exchange session")
    if len(found) < 2:
        raise StrategyError(
            OUT_OF_CALENDAR_RANGE, f"the calendar has no session after {forecast_session}"
        )
    return found[1]


def paper_plan(plan: Any, forecast_session: str) -> dict[str, Any]:
    """The whole plan, for the tournament to search for a cap, with the forecast session as its
    ``decision_date``. ``plan`` is the book's ``ApprovedPlan``, its ``to_dict()``, or the
    tournament's fields."""
    fill = fill_session(forecast_session)
    fields = plan if isinstance(plan, Mapping) else getattr(plan, "to_dict", dict)()
    if not fields:
        raise _bad("a plan is an approved plan or its JSON object")
    _check_evidence(fields.get("evidence_class"), "the plan")
    # Only the book's plans have a period, and theirs is the fill session.
    name, wanted = ("period", fill) if "period" in fields else ("decision_date", forecast_session)
    if fields.get(name) != wanted:
        raise StrategyError(
            PLAN_PERIOD_MISMATCH,
            f"the forecast of {forecast_session} fills on {fill}, so the plan's {name} must be "
            f"{wanted}, not {fields.get(name)!r}",
        )
    if "period" in fields or "as_of" in fields:
        check_forecast_before_fill(fields.get("as_of"), fill)
    return {**fields, "decision_date": forecast_session}


def _boundary(operator_config: str | Path, records: Any) -> Any:
    boundary = _tournament("capital_boundary")
    config = boundary.OperatorConfig.load(operator_config)
    return boundary.ActionBoundary(config, boundary.GateVerifier(records))


def _request(notional: float, model_version: Mapping[str, Any]) -> dict[str, Any]:
    boundary = _tournament("capital_boundary")
    try:
        version = boundary.ModelVersion(**model_version)
    except TypeError as error:
        wanted = sorted(boundary.ModelVersion.__dataclass_fields__)
        raise _bad(f"a model version has exactly {wanted}") from error
    return {"mode": "paper", "notional": notional, "model_version": version}


def authorise(
    plan: Any,
    *,
    forecast_session: str,
    notional: float,
    model_version: Mapping[str, Any],
    operator_config: str | Path,
    records: Any,
    evidence_class: str | None = None,
) -> dict[str, Any]:
    """Whether the plan may be traded on paper now, by the tournament's checks. Trades nothing.

    ``operator_config`` is the path of the operator's file. ``records`` is
    :func:`open_core_records` or anything with the tournament's three read methods."""
    _check_evidence(evidence_class, "the request")
    ready = paper_plan(plan, forecast_session)
    with _tournament_refusals():
        boundary = _boundary(operator_config, records)
        return boundary.authorize(_request(notional, model_version), ready)


def starting_book(cash: float) -> dict[str, Any]:
    """A book with only cash, for the first step."""
    return {"session": None, "positions": {}, "cash": _number(cash, "cash"), "marks": {}}


def _checked_book(book: Mapping[str, Any], fill: str, tape: Tape) -> Mapping[str, Any]:
    if set(book) != {"session", "positions", "cash", "marks"}:
        raise _bad("a book has exactly session, positions, cash and marks")
    session, positions, marks = book["session"], book["positions"], book["marks"]
    if not isinstance(positions, Mapping) or not isinstance(marks, Mapping):
        raise _bad("a book's positions and marks map names to numbers")
    if session is None and not positions:
        return book
    if not isinstance(session, str) or set(marks) != set(positions):
        raise _bad("a book with positions has a session and a mark for each of them")
    if session >= fill:
        raise StrategyError(BOOK_NOT_BEFORE_FILL, f"the book already traded on {session}")
    for name, mark in marks.items():
        now = tape.get(name, {}).get(session)
        if now is None or not math.isclose(now, _number(mark, f"mark {name}"), rel_tol=1e-9):
            raise StrategyError(
                TAPE_REBASED, f"{name} was marked at {mark} on {session}; the tape now has {now}"
            )
    return book


def execute(
    plan: Any,
    *,
    forecast_session: str,
    book: Mapping[str, Any],
    tape: Tape,
    notional: float,
    model_version: Mapping[str, Any],
    operator_config: str | Path,
    records: Any,
    evidence_class: str | None = None,
    allow_empty: bool = False,
) -> dict[str, Any]:
    """Authorise, then simulate the plan at the next session's open.

    ``book`` is :func:`starting_book` or the ``book_after`` of the step before. ``tape`` is
    ``OpenTape.opens``, up to the fill session at least. With nothing held and nothing planned the
    tournament refuses the step, unless ``allow_empty``: it is then a step without orders."""
    _check_evidence(evidence_class, "the request")
    ready = paper_plan(plan, forecast_session)
    fill = fill_session(forecast_session)
    book = _checked_book(book, fill, tape)
    weights = ready.get("target_weights")
    names = {*book["positions"], *(weights if isinstance(weights, Mapping) else ())}
    paper = _tournament("paper")
    with _tournament_refusals():
        opens, decision_prices = {}, {}
        for name in sorted(names):
            values = tape.get(name, {})
            if fill in values:
                opens[name] = paper.OpenPrice(values[fill], fill, PRICE_SOURCE)
            if seen := [session for session in values if session <= forecast_session]:
                decision_prices[name] = values[max(seen)]
        done = _boundary(operator_config, records).execute_paper(
            _request(notional, model_version),
            ready,
            positions=book["positions"],
            cash=book["cash"],
            opens=opens,
            decision_prices=decision_prices,
            **({"session": fill} if allow_empty else {}),
        )
    positions = done["execution"]["positions"]
    return {
        **done,
        "format": EXECUTION_FORMAT,
        "forecast_session": forecast_session,
        "fill_session": fill,
        "book_before": dict(book),
        "book_after": {
            "session": fill,
            "positions": positions,
            "cash": done["execution"]["cash"],
            "marks": {name: tape[name][fill] for name in positions},
        },
    }


def _check_execution(record: Any) -> Mapping[str, Any]:
    if not isinstance(record, Mapping):
        raise _bad("an execution is a JSON object")
    _check_evidence(record.get("evidence_class"), "the execution")
    if record.get("format") != EXECUTION_FORMAT:
        raise _bad(f"an execution is a {EXECUTION_FORMAT}")
    return record


def monitor(
    executions: Sequence[Mapping[str, Any]],
    *,
    scores: Mapping[str, float | None],
    universe: Sequence[str],
    max_drawdown: float,
    min_covered_share: float,
    evidence_class: str | None = None,
) -> dict[str, Any]:
    """The tournament's fast triggers over executions, given in order, and the latest forecast.

    Equity is the value before the first step and after each one, so a loss since the last fill
    is not seen. ``scores`` is the latest forecast; the covered share is the part of ``universe``
    with a finite score. The answer is ``continue`` or ``rollback``: it changes nothing."""
    _check_evidence(evidence_class, "the request")
    steps = [_check_execution(record) for record in executions]
    if not steps or not universe:
        raise _bad("a monitor needs at least one execution and a universe")
    values = {
        name: math.nan if value is None or type(value) not in (int, float) else float(value)
        for name, value in scores.items()
    }
    try:
        for before, after in zip(steps, steps[1:], strict=False):
            if after["book_before"] != before["book_after"]:
                raise StrategyError(
                    PAPER_CHAIN_BROKEN,
                    f"the step of {after['fill_session']} did not start from the book that the "
                    f"step of {before['fill_session']} left",
                )
        equity = [steps[0]["execution"]["nav_before"]]
        equity += [step["execution"]["reconciliation"]["nav"] for step in steps]
        equity = [_number(value, "nav") for value in equity]
        sessions = [step["fill_session"] for step in steps]
    except (KeyError, TypeError) as error:
        raise _bad("an execution lacks one of its fields") from error
    names = set(universe)
    covered = sum(math.isfinite(values.get(name, math.nan)) for name in names) / len(names)
    with _tournament_refusals():
        result = _tournament("monitors").fast_triggers(
            equity=equity,
            max_drawdown=max_drawdown,
            forecasts=list(values.values()),
            covered_share=covered,
            min_covered_share=min_covered_share,
        )
    return {**result, "covered_share": covered, "equity": equity, "fill_sessions": sessions}


def open_core_records(state_dir: str | Path, owner_header: str | Path) -> Any:
    """Core's gate records in the instance at ``state_dir``, read as the header file's owner."""
    from .score_client import _authorization

    boundary = _tournament("capital_boundary")
    token = _authorization(owner_header).removeprefix("Bearer ")
    try:
        return boundary.CoreRecords(state_dir, token)
    except Exception as error:  # noqa: BLE001 - only the kind, so no message has the credential
        raise StrategyError(
            CORE_RECORDS_UNAVAILABLE, f"{type(error).__name__} from the instance state"
        ) from None


def write_open_tape(tape: OpenTape, path: str | Path) -> None:
    """The backtest's tape as the file ``paper execute`` reads. An existing file is refused."""
    text = json.dumps({"format": TAPE_FORMAT, "opens": tape.opens}, sort_keys=True, allow_nan=False)
    with Path(path).open("x", encoding="utf-8") as handle:
        handle.write(text)


def read_json(path: str | Path, kind: type = dict) -> Any:
    try:
        value = json.loads(Path(path).read_text("utf-8"), object_pairs_hook=_unique)
    except (OSError, ValueError, RecursionError) as error:
        raise _bad(f"{path} could not be read: {error}") from error
    if not isinstance(value, kind):
        raise _bad(f"{path} must hold a JSON {'object' if kind is dict else 'list'}")
    return value


def read_open_tape(path: str | Path) -> dict[str, dict[str, float]]:
    found = read_json(path)
    opens = found.get("opens")
    if found.get("format") != TAPE_FORMAT or not isinstance(opens, dict):
        raise _bad(f"{path} is not a {TAPE_FORMAT}")
    if not all(isinstance(values, dict) for values in opens.values()):
        raise _bad(f"{path}: opens maps each entity to its sessions")
    return opens


def read_book(path: str | Path) -> dict[str, Any]:
    """The book an earlier ``paper execute`` left, from its saved output."""
    book = _check_execution(read_json(path)).get("book_after")
    if not isinstance(book, dict):
        raise _bad(f"{path} has no book_after")
    return book
