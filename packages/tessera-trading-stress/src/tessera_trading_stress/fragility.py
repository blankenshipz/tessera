"""Moves each numeric setting by 20% down and up, one at a time, and marks what breaks.

``evaluate(settings)`` returns a number, or a mapping with any of ``metric`` (the number to
compare), ``broken`` (a bool) and ``limit_breaches`` (a list of codes); at least ``metric`` or
``broken`` must be there. It gets its own copy of the settings each time.

A move breaks the results when the evaluation raises, returns something unusable, says it is
broken, breaches a limit, or fails the break rule. The rule is ``rule(baseline, moved)`` on two
metrics and returns the reasons it broke, if any; the default is :class:`BreakRule`. A setting is
``fragile`` when either move breaks.

Whole-number settings stay whole and are rounded away from the original, so they move by at least
20% and never by nothing: 3 becomes 2 and 4. Settings inside nested objects are moved too, and
named with dots. What cannot be moved (text, true/false, lists, zero) is listed with the reason,
not passed over. When the unmoved settings are already broken, nothing can be compared and the
report is ``failed``.
"""

from __future__ import annotations

import copy
import math
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any

from ._common import StressRefused, number
from .record import SYNTHETIC, check_label, digest, plain

#: Each setting is moved by this share of itself. Not a parameter.
PERTURBATION = Fraction(1, 5)
_MOVES = (("-20%", 1 - PERTURBATION), ("+20%", 1 + PERTURBATION))


@dataclass(frozen=True)
class BreakRule:
    """The metric changed sign, or got worse by more than ``max_degradation`` of its own size.

    The default allows a little more than a proportional response to a 20% move. A sign change
    counts in both directions, since the conclusion depended on the setting either way.
    """

    max_degradation: float = 0.25
    higher_is_better: bool = True

    def __post_init__(self) -> None:
        number(self.max_degradation, "max_degradation", low=0.0)

    def __call__(self, baseline: float, moved: float) -> list[str]:
        reasons = []
        if baseline != 0.0 and (moved == 0.0 or (moved > 0.0) != (baseline > 0.0)):
            reasons.append("metric_sign_flip")
        worse = baseline - moved if self.higher_is_better else moved - baseline
        if worse > self.max_degradation * abs(baseline):
            reasons.append("metric_degraded")
        return reasons


@dataclass(frozen=True)
class FragilityReport:
    label: str
    outcome: str  # ``completed``, or ``failed`` when the unmoved settings are broken
    settings_digest: str
    baseline: Mapping[str, Any]
    settings: tuple[Mapping[str, Any], ...]
    not_perturbed: tuple[Mapping[str, str], ...]
    gate_verdict: bool = field(default=False, init=False)

    @property
    def fragile(self) -> tuple[str, ...]:
        """The names of the fragile settings."""
        return tuple(row["setting"] for row in self.settings if row["fragile"])

    def as_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "gate_verdict": self.gate_verdict,
            "outcome": self.outcome,
            "settings_digest": self.settings_digest,
            "baseline": dict(self.baseline),
            "settings": [dict(row) for row in self.settings],
            "not_perturbed": [dict(row) for row in self.not_perturbed],
            "fragile": list(self.fragile),
        }


def _leaves(settings: Mapping[str, Any], path: tuple[str, ...] = ()) -> Iterator[tuple]:
    for key in sorted(settings):
        value = settings[key]
        if isinstance(value, Mapping):
            yield from _leaves(value, (*path, key))
        else:
            yield (*path, key), value


def _cannot_move(value: Any) -> str | None:
    if isinstance(value, bool):
        return "boolean"
    if not isinstance(value, (int, float)):
        return "not_numeric"
    return "zero" if value == 0 else None


def perturbed_value(value: int | float, factor: Fraction) -> int | float:
    """``value`` times ``factor``; a whole number is rounded away from ``value``."""
    if isinstance(value, float):
        return value * float(factor)
    exact = value * factor
    return math.floor(exact) if exact < value else math.ceil(exact)


def _with(settings: Mapping[str, Any], path: tuple[str, ...], value: Any) -> dict[str, Any]:
    changed = copy.deepcopy(dict(settings))
    inner = changed
    for key in path[:-1]:
        inner = inner[key]
    inner[path[-1]] = value
    return changed


def _evaluate(evaluate: Callable[[dict[str, Any]], Any], settings: dict[str, Any]) -> dict:
    """The metric and every reason the evaluation is broken by itself."""
    try:
        found = evaluate(settings)
    except Exception as error:  # noqa: BLE001 - an evaluation that raises is a broken result
        return {"metric": None, "reasons": ["evaluation_error"], "error": type(error).__name__}
    if not isinstance(found, Mapping):
        found = {"metric": found}
    metric, broken = found.get("metric"), found.get("broken", False)
    breaches = found.get("limit_breaches", ())
    if (
        ("metric" not in found and "broken" not in found)
        or type(broken) is not bool
        or isinstance(breaches, str)
        or not isinstance(breaches, Sequence)
        or not all(isinstance(code, str) for code in breaches)
    ):
        return {"metric": None, "reasons": ["result_invalid"]}
    reasons = []
    if metric is not None:
        try:
            metric = number(metric, "metric")
        except StressRefused:
            metric = None
            reasons.append("result_invalid")
    elif "metric" in found:
        reasons.append("result_invalid")
    if broken:
        reasons.append("reported_broken")
    if breaches:
        reasons.append("limit_breached")
    out: dict[str, Any] = {"metric": metric, "reasons": reasons}
    return {**out, "limit_breaches": sorted(set(breaches))} if breaches else out


def _apply_rule(rule: Callable[[float, float], Any], baseline: Any, moved: Any) -> list[str]:
    if baseline is None and moved is None:
        return []
    if baseline is None or moved is None:
        return ["metric_missing"]
    try:
        found = rule(baseline, moved)
        if isinstance(found, bool):
            return ["break_rule"] if found else []
        found = list(found)
        if not all(isinstance(reason, str) for reason in found):
            raise TypeError("reasons must be strings")
        return found
    except Exception:  # noqa: BLE001 - a rule that cannot decide does not clear the setting
        return ["break_rule_error"]


def check_fragility(
    settings: Mapping[str, Any],
    evaluate: Callable[[dict[str, Any]], Any],
    *,
    break_rule: Callable[[float, float], Any] | None = None,
    label: str = SYNTHETIC,
) -> FragilityReport:
    """Move every numeric setting. ``label`` is that of the tape ``evaluate`` runs on."""
    if not isinstance(settings, Mapping):
        raise StressRefused("settings_invalid", "settings must be an object")
    plain(settings)  # refuses what has no canonical form, such as NaN
    rule = BreakRule() if break_rule is None else break_rule
    leaves = list(_leaves(settings))
    skipped = tuple(
        {"setting": ".".join(path), "reason": reason}
        for path, value in leaves
        if (reason := _cannot_move(value)) is not None
    )
    baseline = _evaluate(evaluate, copy.deepcopy(dict(settings)))
    rows = []
    for path, value in leaves if not baseline["reasons"] else ():
        if _cannot_move(value) is not None:
            continue
        moves = []
        for move, factor in _MOVES:
            moved = perturbed_value(value, factor)
            found = _evaluate(evaluate, _with(settings, path, moved))
            if not found["reasons"] or found["metric"] is not None:
                found["reasons"] += _apply_rule(rule, baseline["metric"], found["metric"])
            moves.append({"move": move, "value": moved, **found, "broken": bool(found["reasons"])})
        rows.append(
            {
                "setting": ".".join(path),
                "value": value,
                "moves": moves,
                "fragile": any(entry["broken"] for entry in moves),
            }
        )
    return FragilityReport(
        label=check_label(label),
        outcome="failed" if baseline["reasons"] else "completed",
        settings_digest=digest(settings),
        baseline=baseline,
        settings=tuple(rows),
        not_perturbed=skipped,
    )
