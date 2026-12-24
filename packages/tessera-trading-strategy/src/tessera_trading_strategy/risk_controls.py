"""The book limits, operating envelope and risk guard a spec may set, and the record they leave.

The three spec sections hold the settings of ``tessera-trading-book``'s ``BookLimits``,
``EnvelopeConfig`` and ``GuardLimits`` by their own names, with a wind-down schedule as a list of
fractions. The book's replay applies them, so a breach changes the book and with it every return
after it:

* ``limits`` shape each plan. A soft limit also sells a holding that has drifted above it, but only
  as far as the turnover and participation limits allow. A ``mandatory`` position or gross limit is
  met first, outside the turnover limit and outside a soft participation limit. A ``mandatory``
  participation limit forces no sale: it caps every trade, those forced sales included;
* ``envelope`` checks each period's inputs before the plan. A failed check replaces the plan by
  ``hold`` (nothing trades) or by the wind-down schedule;
* ``guard`` acts last, on the plan's weights at the open's prices, and only cuts. It measures
  drawdown and period loss on the book's value before trading costs, so they can trigger later
  than net returns suggest.

**Refused rather than ignored.** A setting the run has no data for would look like a control and be
none: ``max_sector_weight`` (no sectors) and ``vol_min``/``vol_max`` (no measured volatility). So
are ``limits`` or a ``guard`` that set nothing, and a guard's wind-down that nothing can start. An
``envelope`` always has a coverage rule, so it is never empty, even with ``min_coverage`` 0.
``capital_usd`` stays beside the spec's fields, where it always was.

**Accepted, but never changes a trade.** ``envelope.max_input_age_sessions`` always passes, because
a run's inputs are always 0 sessions old. ``envelope.low_overlap.review_below`` only grades the
overlap in the record; ``hold_below`` is the one that acts.

**Not used here.** The kill switch of :mod:`.guards` belongs to the stress engine, which marks a
book on faulty prices. The replay has no step for it, and its two own limits have no work here:
inputs are never old, because a run that lacks a session's closes or forecast is refused, and
``limits.max_turnover`` trims the trade that ``max_period_turnover`` could only block.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping
from dataclasses import MISSING, asdict, dataclass, fields
from typing import TYPE_CHECKING, Any

from tessera_trading_book import (
    BookLimits,
    EnvelopeConfig,
    GuardLimits,
    LowOverlapRule,
    ReplayResult,
    WindDownSchedule,
)

from .errors import INVALID_STRATEGY_SPEC, StrategyError

if TYPE_CHECKING:
    from .spec import StrategySpec

RISK_CONTROLS_FORMAT = "tessera-trading-strategy-risk-controls-v1"

_NOT_HERE = {
    "capital_usd": "set capital_usd beside the spec's fields",
    "turnover_convention": "turnover is always half-sum, as in periods.json",
    "max_sector_weight": "a run has no sector data",
    "vol_min": "a run measures no market volatility",
    "vol_max": "a run measures no market volatility",
}


def _invalid(detail: str) -> StrategyError:
    return StrategyError(INVALID_STRATEGY_SPEC, detail)


@dataclass(frozen=True)
class LimitSettings:
    """``BookLimits`` without the capital, which is not part of the spec. ``max_turnover`` is
    half-sum, per period."""

    max_position_weight: float | None = None
    max_gross: float | None = None
    max_turnover: float | None = None
    max_participation: float | None = None
    mandatory: tuple[str, ...] = ()

    def book_limits(self, capital_usd: float) -> BookLimits:
        return BookLimits(**asdict(self), capital_usd=capital_usd)


def _plain_number(value: Any) -> Any:
    """One form per value, so 1, 1.0 and (for zero) -0.0 cannot give different spec digests."""
    return value + 0.0 if type(value) in (int, float) else value


def _make(cls: type, value: Any, name: str) -> Any:
    """An object of the spec as ``cls``, refused with a code whatever is wrong with it."""
    if isinstance(value, cls):
        return value
    if not isinstance(value, Mapping):
        raise _invalid(f"{name} must be an object")
    known = {field.name: field for field in fields(cls)}
    for key in value:
        if key in _NOT_HERE:
            raise _invalid(f"{name}.{key} is not accepted: {_NOT_HERE[key]}")
        if key not in known:
            raise _invalid(f"{name} has an unknown field {key!r}")
    for key, field in known.items():
        if field.default is MISSING and field.default_factory is MISSING and key not in value:
            raise _invalid(f"{name} needs {key!r}")
    try:
        given = {key: _plain_number(item) for key, item in value.items()}
        for key, wanted in (("wind_down", "fractions"), ("mandatory", "limit names")):
            if given.get(key) is not None and not isinstance(given[key], list | tuple):
                raise ValueError(f"{key} must be a list of {wanted}")
        if given.get("wind_down") is not None:
            given["wind_down"] = WindDownSchedule(tuple(map(_plain_number, given["wind_down"])))
        if given.get("low_overlap") is not None:
            given["low_overlap"] = _make(LowOverlapRule, given["low_overlap"], "low_overlap")
        return cls(**given)
    except (AttributeError, TypeError, ValueError, ArithmeticError) as error:
        raise _invalid(f"{name}: {error}") from error


def _refuse_unavailable(section: Any, name: str, keys: tuple[str, ...]) -> None:
    """The same refusals for a ready-made object as for a spec file's."""
    for key in keys:
        if getattr(section, key) is not None:
            raise _invalid(f"{name}.{key} is not accepted: {_NOT_HERE[key]}")


def read_limits(value: Any) -> LimitSettings:
    found = _make(LimitSettings, value, "limits")
    try:
        # The book's own checks, on any capital: the run's is not known to the spec.
        checked = found.book_limits(1.0)
    except (TypeError, ValueError, ArithmeticError) as error:
        raise _invalid(f"limits: {error}") from error
    names = [field.name for field in fields(LimitSettings) if field.name != "mandatory"]
    if all(getattr(checked, name) is None for name in names):
        raise _invalid(f"limits sets none of {names}")
    return LimitSettings(
        **{name: getattr(checked, name) for name in names},
        mandatory=tuple(sorted(checked.mandatory)),
    )


def read_envelope(value: Any) -> EnvelopeConfig:
    found = _make(EnvelopeConfig, value, "envelope")
    _refuse_unavailable(found, "envelope", ("vol_min", "vol_max"))
    return found


def read_guard(value: Any) -> GuardLimits:
    found = _make(GuardLimits, value, "guard")
    names = [
        "max_position_weight",
        "max_gross",
        "max_drawdown",
        "max_period_loss",
        "max_price_shock",
    ]
    if all(getattr(found, name) is None for name in names):
        raise _invalid(f"guard sets none of {names}")
    if found.wind_down is not None and found.max_drawdown is None and found.max_period_loss is None:
        raise _invalid("guard.wind_down only acts with max_drawdown or max_period_loss")
    return found


def book_limits(spec: StrategySpec, capital_usd: float) -> BookLimits:
    """The spec's limits, if any, with the run's capital."""
    return (spec.limits or LimitSettings()).book_limits(capital_usd)


def _envelope_record(plan: Any) -> dict[str, Any]:
    report = plan.envelope_report
    return {
        "fallback": plan.fallback,
        "fallback_reason": plan.fallback_reason,
        "checks": [asdict(check) for check in report.system_checks],
        "low_overlap": asdict(plan.low_overlap),
        "name_failures": {name: list(why) for name, why in report.name_failures.items()},
    }


def _guard_record(output: Any) -> dict[str, Any]:
    return {
        "interventions": [
            {"reason": item.reason, "fallback": item.fallback_mode, "trims": item.trim_amounts}
            for item in output.interventions
        ],
        "unresolved": output.unresolved,
    }


def risk_controls_record(
    result: ReplayResult, spec: StrategySpec, capital_usd: float
) -> dict[str, Any] | None:
    """The content of ``risk_controls.json``, or None when the spec configures no control.

    ``configured`` holds the settings in force, and ``periods`` has every period with one entry per
    configured section. ``summary`` counts periods, except ``limit_findings``, which counts the
    findings by limit and status. A limit finding is about the plan, before the guard acted;
    ``gross`` is the book's after both."""
    if not spec.has_risk_controls:
        return None
    configured: dict[str, Any] = {}
    if spec.limits is not None:
        configured["limits"] = asdict(spec.limits) | {"capital_usd": capital_usd}
    if spec.envelope is not None:
        configured["envelope"] = asdict(spec.envelope)
    if spec.guard is not None:
        configured["guard"] = asdict(spec.guard)

    fallbacks: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    findings: Counter[tuple[str, str]] = Counter()
    guarded = 0
    periods = []
    for record, weights in zip(result.records, result.weights, strict=True):
        entry: dict[str, Any] = {"period": record.period, "gross": math.fsum(weights.values())}
        plan, output = record.plan, record.guard_output
        if spec.limits is not None:
            # Limits are applied twice, before and after the band, and may find the same twice.
            found = [] if plan is None else dict.fromkeys(plan.constraint_report.findings)
            entry["limits"] = [asdict(item) for item in found]
            findings.update((item.limit, item.status) for item in found)
        if spec.envelope is not None:
            entry["envelope"] = None if plan is None else _envelope_record(plan)
            if plan is not None and plan.fallback_reason is not None:
                fallbacks[plan.fallback_reason] += 1
        if output is not None:
            entry["guard"] = _guard_record(output)
            guarded += bool(output.interventions)
            reasons.update({item.reason for item in output.interventions})
        periods.append(entry)

    summary: dict[str, Any] = {"periods": len(periods)}
    if spec.limits is not None:
        summary["limit_findings"] = {
            f"{limit}:{status}": count for (limit, status), count in findings.items()
        }
    if spec.envelope is not None:
        summary["envelope_fallback_periods"] = fallbacks.total()
        summary["envelope_fallback_reasons"] = dict(fallbacks)
    if spec.guard is not None:
        summary["guard_intervention_periods"] = guarded
        summary["guard_reasons"] = dict(reasons)
    return {
        "format": RISK_CONTROLS_FORMAT,
        "configured": configured,
        "summary": summary,
        "periods": periods,
    }
