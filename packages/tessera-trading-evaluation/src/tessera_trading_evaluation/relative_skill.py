"""Pairwise relative skill on common support, and scores on the names actually traded.

**Input.** For each contestant, records of ``date``, ``instrument`` and ``loss``: a non-negative
score where lower is better (a weighted interval score or CRPS, say), computed upstream.

**Relative skill.** Two contestants are compared only on the date and instrument pairs both
scored, so a missed day or a late entrant needs no special handling. Losses are averaged over the
common names of each day, then over days, so every day counts once. ``loss_ratio`` is
``mean_loss_a / mean_loss_b`` and ``relative_skill`` is ``1 - loss_ratio``: above 0, ``a`` lost
less. Both are ``None`` when ``b`` has no loss at all.

**Traded names.** The same day-averaged loss on only the pairs a contestant traded. Secondary: each
contestant chose its own names, so these scores are not comparable with each other.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from itertools import combinations
from typing import Any

from ._common import (
    EvaluationRefused,
    by_date,
    check_rows,
    check_text,
    field,
    mean,
    merge_tags,
    tags,
)

Losses = dict[tuple[str, str], float]
Rows = Iterable[Mapping[str, Any]]


def _losses(rows: Rows, name: str) -> tuple[Losses, dict[str, Any]]:
    records = check_rows(rows, name)
    found: Losses = {}
    for day, members in by_date(records).items():
        for row in members:
            loss = field(row, "loss")
            if loss < 0:
                raise EvaluationRefused("value_invalid", f"{name} has a negative loss")
            found[day, row["instrument"]] = loss
    return found, tags(records)


def _daily_mean(losses: Losses, support: Iterable[tuple[str, str]]) -> float:
    days: dict[str, list[float]] = {}
    for key in sorted(support):
        days.setdefault(key[0], []).append(losses[key])
    return mean([mean(values) for values in days.values()])


def _size(support: Iterable[tuple[str, str]]) -> dict[str, int]:
    pairs = list(support)
    return {
        "days": len({day for day, _ in pairs}),
        "instruments": len({name for _, name in pairs}),
        "pairs": len(pairs),
    }


def _compare(name_a: str, a: Losses, name_b: str, b: Losses) -> dict[str, Any]:
    common = a.keys() & b.keys()
    out: dict[str, Any] = {
        "a": name_a,
        "b": name_b,
        "support": {"common": _size(common), "a": _size(a), "b": _size(b)},
    }
    if not common:
        return {**out, "status": "no_common_support"}
    loss_a, loss_b = _daily_mean(a, common), _daily_mean(b, common)
    ratio = loss_a / loss_b if loss_b > 0 else None
    return {
        **out,
        "status": "compared",
        "mean_loss_a": loss_a,
        "mean_loss_b": loss_b,
        "loss_ratio": ratio,
        "relative_skill": None if ratio is None else 1.0 - ratio,
    }


def pairwise_relative_skill(name_a: str, rows_a: Rows, name_b: str, rows_b: Rows) -> dict[str, Any]:
    """``a`` against ``b``. Refused when they share no date and instrument."""
    if check_text(name_a, "contestant") == check_text(name_b, "contestant"):
        raise EvaluationRefused("parameter_invalid", "a contestant is not compared with itself")
    a, tags_a = _losses(rows_a, name_a)
    b, tags_b = _losses(rows_b, name_b)
    out = _compare(name_a, a, name_b, b)
    if out["status"] != "compared":
        raise EvaluationRefused(out["status"], f"{name_a} and {name_b} scored nothing in common")
    return {**merge_tags(tags_a, tags_b), **out}


def relative_skill_table(
    contestants: Mapping[str, Rows], traded: Mapping[str, Rows] | None = None
) -> dict[str, Any]:
    """Every pair of contestants in name order, and traded-names scores where ``traded`` lists a
    contestant's ``date, instrument`` records. A pair with nothing in common says so in its
    ``status`` and does not stop the others."""
    if not isinstance(contestants, Mapping) or len(contestants) < 2:
        raise EvaluationRefused("too_few_contestants", "relative skill needs two contestants")
    names = sorted(check_text(name, "contestant") for name in contestants)
    scored = {name: _losses(contestants[name], name) for name in names}
    unknown = sorted(set(traded or {}) - set(names))
    if unknown:
        raise EvaluationRefused("contestant_unknown", f"traded but not scored: {unknown}")
    trades = {name: check_rows(rows, f"{name} traded") for name, rows in (traded or {}).items()}
    out = {
        **merge_tags(*(tag for _, tag in scored.values()), *map(tags, trades.values())),
        "pairs": [_compare(a, scored[a][0], b, scored[b][0]) for a, b in combinations(names, 2)],
    }
    if traded is not None:
        out["traded_names"] = {
            "role": "secondary",
            "scores": [_traded(n, scored[n][0], trades[n]) for n in names if n in trades],
        }
    return out


def _traded(name: str, losses: Losses, rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    pairs = [(day, row["instrument"]) for day, members in by_date(rows).items() for row in members]
    scored = [key for key in pairs if key in losses]
    return {
        "contestant": name,
        "traded": _size(pairs),
        "traded_and_scored": _size(scored),
        "traded_without_score": len(pairs) - len(scored),
        "mean_loss_traded": _daily_mean(losses, scored) if scored else None,
        "mean_loss_all": _daily_mean(losses, losses),
    }


def traded_names_scores(name: str, rows: Rows, traded: Rows) -> dict[str, Any]:
    """One contestant's loss on the names it traded, beside its loss on everything it scored."""
    losses, own = _losses(rows, check_text(name, "contestant"))
    trades = check_rows(traded, f"{name} traded")
    return {
        **merge_tags(own, tags(trades)),
        "role": "secondary",
        **_traded(name, losses, trades),
    }
