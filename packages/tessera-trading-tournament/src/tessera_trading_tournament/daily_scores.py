"""Score one day from the committed bytes: each entry's rank correlation with the outcomes."""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from tessera_trading_tournament.commitments import (
    FORECAST_FILE_FORMAT,
    ForecastFormat,
    forecast_rank_scores,
    forecast_time,
    read_rows,
)
from tessera_trading_tournament.records import TournamentRefused, check_number, labelled

if TYPE_CHECKING:  # the ledger imports check_outcome from here
    from tessera_trading_tournament.season_ledger import SeasonLedger

Scorer = Callable[[bytes, bytes], float]
OutcomeCheck = Callable[[bytes, Sequence[str]], None]
_FORECAST_OUTCOME = {"as_of", "horizon", "instrument", "known_at", "target", "value"}


def _ranks(values: Sequence[float]) -> list[float]:
    """1-based ranks, ties sharing their average."""
    order = sorted(range(len(values)), key=values.__getitem__)
    ranks = [0.0] * len(values)
    start = 0
    while start < len(order):
        stop = start
        while stop < len(order) and values[order[stop]] == values[order[start]]:
            stop += 1
        for index in order[start:stop]:
            ranks[index] = (start + stop + 1) / 2
        start = stop
    return ranks


def _column(content: bytes, field: str) -> dict[str, float]:
    rows = read_rows(content)
    names = [row.get("name") for row in rows]
    if not all(isinstance(name, str) and name.strip() for name in names):
        raise TournamentRefused("score_undefined", "each row needs a name, a non-empty string")
    if len(set(names)) != len(names):
        raise TournamentRefused("score_undefined", "rows need unique names")
    return {row["name"]: check_number(row.get(field), field) for row in rows}


def check_outcome(content: bytes, universe: Sequence[str]) -> None:
    """Refuse an outcome file that :func:`rank_ic` could score no entry against: one it cannot
    read, or one without two distinct outcomes among the season's names."""
    found = _column(content, "outcome")
    if len({found[name] for name in universe if name in found}) < 2:
        raise TournamentRefused(
            "score_undefined", "the season's names need at least two distinct outcomes"
        )


def rank_ic(forecast: bytes, outcome: bytes) -> float:
    """Spearman correlation of ``forecast`` with ``outcome`` over the names both files hold."""
    return _rank_correlation(_column(forecast, "forecast"), _column(outcome, "outcome"))


def _rank_correlation(left: Mapping[str, float], right: Mapping[str, float]) -> float:
    names = sorted(set(left) & set(right))
    a, b = _ranks([left[n] for n in names]), _ranks([right[n] for n in names])
    middle = (len(names) + 1) / 2
    spread = math.sqrt(
        math.fsum((x - middle) ** 2 for x in a) * math.fsum((y - middle) ** 2 for y in b)
    )
    if len(names) < 2 or spread == 0.0:
        raise TournamentRefused("score_undefined", "a rank correlation needs two distinct ranks")
    return math.fsum((x - middle) * (y - middle) for x, y in zip(a, b, strict=True)) / spread


def _forecast_outcomes(content: bytes, season_format: ForecastFormat) -> list[dict[str, Any]]:
    """The outcome rows for the season's target and horizon, in the forecast package's own form:
    JSON lines with ``as_of``, ``instrument``, ``target``, ``horizon``, ``value``, ``known_at``
    and maybe ``window_opens_at``. ``as_of`` is that of the forecast the outcome resolves."""
    try:
        lines = [line for line in content.decode("utf-8").splitlines() if line.strip()]
        rows = [json.loads(line) for line in lines]
    except (ValueError, RecursionError):
        raise TournamentRefused("score_undefined", "the outcomes are not JSON lines") from None
    found, keys = [], set()
    for row in rows:
        if not isinstance(row, dict) or set(row) - {"window_opens_at"} != _FORECAST_OUTCOME:
            raise TournamentRefused(
                "score_undefined",
                f"an outcome has exactly {sorted(_FORECAST_OUTCOME)} and maybe window_opens_at",
            )
        if not all(isinstance(row[name], str) for name in ("instrument", "target")):
            raise TournamentRefused("score_undefined", "instrument and target must be text")
        if type(row["horizon"]) is not int:
            raise TournamentRefused("score_undefined", "horizon must be a whole number")
        check_number(row["value"], "value")
        for name in ("as_of", "known_at", "window_opens_at"):
            if name in row:
                forecast_time(row[name], name)
        if (row["target"], row["horizon"]) != (season_format.target, season_format.horizon):
            continue
        key = (row["as_of"], row["instrument"])
        if key in keys:
            raise TournamentRefused("score_undefined", f"two outcomes for {key}")
        keys.add(key)
        found.append(row)
    return found


def check_forecast_outcome(
    content: bytes,
    universe: Sequence[str],
    season_format: ForecastFormat,
    *,
    cutoff: str,
    now: str,
    as_ofs: Collection[str],
) -> None:
    """Refuse outcomes that no entry could be scored against, or that were visible too early.

    ``as_ofs`` are those of the day's entries. An outcome that was known, or whose label window
    opened, before the cutoff could have been seen by a forecast committed in time."""
    values: dict[str, set[float]] = {}
    for row in _forecast_outcomes(content, season_format):
        known = forecast_time(row["known_at"], "known_at")
        in_order = cutoff <= known <= now
        if "window_opens_at" in row:
            opens = forecast_time(row["window_opens_at"], "window_opens_at")
            in_order = in_order and cutoff <= opens < known
        if not in_order:
            raise TournamentRefused(
                "outcome_time_invalid",
                f"{row['instrument']}: the cutoff, window_opens_at, known_at and now are not in "
                "that order",
            )
        if row["instrument"] in universe:
            values.setdefault(row["as_of"], set()).add(float(row["value"]))
    usable = {as_of for as_of, distinct in values.items() if len(distinct) >= 2}
    if not usable or (as_ofs and usable.isdisjoint(as_ofs)):
        raise TournamentRefused(
            "score_undefined",
            f"the season's names need two distinct outcomes for {season_format.target} at horizon "
            f"{season_format.horizon}, as of the same time as an entry",
        )


def forecast_rank_ic(forecast: bytes, outcome: bytes, season_format: ForecastFormat) -> float:
    """:func:`rank_ic` of the rank scores with the outcomes that have the forecast's ``as_of``."""
    found, scores = forecast_rank_scores(forecast, season_format)
    outcomes = {
        row["instrument"]: float(row["value"])
        for row in _forecast_outcomes(outcome, season_format)
        if row["as_of"] == found.as_of
    }
    if not outcomes:
        raise TournamentRefused("score_undefined", f"there are no outcomes as of {found.as_of}")
    return _rank_correlation(scores, outcomes)


def season_scorer(season_format: ForecastFormat) -> tuple[Scorer, str]:
    """The scorer for a season's format and the name recorded with its scores."""
    if season_format.format == FORECAST_FILE_FORMAT:
        return (lambda forecast, outcome: forecast_rank_ic(forecast, outcome, season_format)), (
            "forecast_rank_ic"
        )
    return rank_ic, "rank_ic"


def season_outcome_check(
    season_format: ForecastFormat, *, cutoff: str, now: str, as_ofs: Collection[str]
) -> OutcomeCheck:
    if season_format.format == FORECAST_FILE_FORMAT:
        return lambda content, universe: check_forecast_outcome(
            content, universe, season_format, cutoff=cutoff, now=now, as_ofs=as_ofs
        )
    return check_outcome


def score_day(
    ledger: SeasonLedger,
    trading_date: str,
    *,
    scorer: Scorer | None = None,
    scorer_name: str | None = None,
) -> dict[str, Any]:
    """Score every valid entry of one day at once, with the scorer of the season's format unless
    one is passed. An entry whose statistic is undefined is
    listed as ``unscored`` with the reason, never given a number."""
    default, default_name = season_scorer(ledger.forecast_format)
    scorer, scorer_name = scorer or default, scorer_name or default_name
    outcomes = ledger.rows("outcomes", trading_date=trading_date)
    if ledger.rows("void_days", trading_date=trading_date):
        raise TournamentRefused("day_is_void", f"{trading_date} was voided")
    if not outcomes:
        raise TournamentRefused("outcome_missing", f"{trading_date} has no outcomes")
    outcome = ledger.content("outcomes", outcomes[0]["seq"])
    values: dict[str, float] = {}
    unscored: dict[str, str] = {}
    for entry in ledger.rows("commitments", trading_date=trading_date, status="committed"):
        try:
            value = scorer(ledger.content("commitments", entry["seq"]), outcome)
            values[entry["contestant_id"]] = check_number(value, "score")
        except TournamentRefused as error:
            if error.code == "ledger_tampered":
                raise
            unscored[entry["contestant_id"]] = str(error)
    recorded = ledger.add_daily_scores(trading_date, values, scorer=scorer_name)
    return labelled({"trading_date": trading_date, "scores": recorded, "unscored": unscored})


def daily_differences(
    ledger: SeasonLedger, contestant_id: str, comparator_id: str
) -> list[tuple[str, float]]:
    """``contestant - comparator`` on each day both were scored, in date order."""
    series = []
    for ident in (contestant_id, comparator_id):
        ledger.contestant(ident)
        rows = ledger.rows("daily_scores", contestant_id=ident)
        series.append({row["trading_date"]: row["value"] for row in rows})
    left, right = series
    return [(day, left[day] - right[day]) for day in sorted(set(left) & set(right))]
