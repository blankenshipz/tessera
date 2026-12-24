"""The replay rules: C against A, and D-sim against D-rec.

Every margin, level and tolerance is a required field, because the design leaves each one open.
A rule is pinned in the ledger before the first run and evaluated only on finished runs there.
All scores are losses (lower is better) unless noted.

``c_vs_a`` reads the metrics ``crps``, ``qlike``, ``tw_crps`` (threshold-weighted CRPS) and
``tail_day`` (1 on a tail day, else 0), and the policy engine's book figures:

* not worse on CRPS and on QLIKE: a paired one-sided Diebold-Mariano test rejects "worse by at
  least the margin" at ``alpha``;
* better on ``tw_crps`` over the tail days: the same test with no margin, at ``tail_alpha``
  (0.5 asks only for a lower mean);
* turnover and drawdown no higher than A's, beyond the stated tolerances.

``d_sim_vs_d_rec`` reads ``crps_volatility``, ``crps_returns``, ``covered`` (1 or a fraction when
the conformal range held) and ``ess_drop`` (the day's fall in effective sample size):

* better on both CRPS metrics at ``alpha``;
* coverage no worse on high-shift days: the third of days (rounded down, ties to the earlier day)
  where D-sim's ``ess_drop`` is largest. "Worse" means further below ``nominal_coverage``, so
  ranges that cover too much are left to CRPS to penalise.

The verdict is ``admitted_to_season`` or ``not_admitted``. Neither promotes anything.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, fields
from typing import Any, ClassVar

from tessera_stats import diebold_mariano
from tessera_trading_replay.ledger import ReplayLedger
from tessera_trading_replay.records import (
    ReplayRefused,
    check_count,
    check_fields,
    check_number,
    check_text,
    digest_of,
    labelled,
)
from tessera_trading_replay.schedule import RunState

RULE_FORMAT = "tessera-trading-replay-rule-v1"
RESULT_FORMAT = "tessera-trading-replay-result-v1"
SHIFT_BENCHMARK_VERDICTS = ("cut", "survives")


@dataclass(frozen=True)
class _Rule:
    candidate: str
    comparator: str
    alpha: float
    dm_horizon: int  # the label horizon in days; the test keeps dm_horizon - 1 autocovariances
    minimum_days: int

    kind: ClassVar[str] = ""
    # What must be identical between the two runs for the pair to be a pair.
    paired_on: ClassVar[tuple[str, ...]] = ()

    def __post_init__(self) -> None:
        check_text(self.candidate, "candidate")
        check_text(self.comparator, "comparator")
        if self.candidate == self.comparator:
            raise ReplayRefused("invalid_field", "a contestant cannot be its own comparator")
        self._number("alpha", above=0.0, below=1.0)
        check_count(self.dm_horizon, "dm_horizon", low=1)
        check_count(self.minimum_days, "minimum_days", low=3)

    def _number(self, name: str, **bounds: float) -> None:
        object.__setattr__(self, name, check_number(getattr(self, name), name, **bounds))

    def to_dict(self) -> dict[str, Any]:
        return {"format": RULE_FORMAT, "rule": self.kind, **asdict(self)}

    @property
    def digest(self) -> str:
        return digest_of(self.to_dict())

    def checks(self, candidate: RunState, comparator: RunState) -> list[dict[str, Any]]:
        raise NotImplementedError


@dataclass(frozen=True)
class CVersusA(_Rule):
    crps_margin: float
    qlike_margin: float
    tail_alpha: float
    minimum_tail_days: int
    turnover_tolerance: float
    drawdown_tolerance: float

    kind: ClassVar[str] = "c_vs_a"
    paired_on: ClassVar[tuple[str, ...]] = ("architecture", "data", "seeds", "schedule")

    def __post_init__(self) -> None:
        super().__post_init__()
        for name in ("crps_margin", "qlike_margin", "turnover_tolerance", "drawdown_tolerance"):
            self._number(name, low=0.0)
        self._number("tail_alpha", above=0.0, below=1.0)
        check_count(self.minimum_tail_days, "minimum_tail_days", low=3)

    def checks(self, candidate: RunState, comparator: RunState) -> list[dict[str, Any]]:
        days = sorted(candidate.scores)
        flags = _series(candidate, "tail_day", days)
        if flags != _series(comparator, "tail_day", days) or set(flags) - {0.0, 1.0}:
            raise ReplayRefused(
                "tail_days_invalid", "tail_day must be 0 or 1 and the same in both runs"
            )
        tail = [day for day, flag in zip(days, flags, strict=True) if flag]
        if len(tail) < self.minimum_tail_days:
            raise ReplayRefused(
                "too_few_tail_days", f"{len(tail)} tail days, {self.minimum_tail_days} needed"
            )
        if candidate.book is None or comparator.book is None:
            raise ReplayRefused(
                "book_metrics_missing", "both runs need the policy engine's turnover and drawdown"
            )
        found = [
            self._paired(f"{metric}_not_worse", candidate, comparator, metric, days, margin=margin)
            for metric, margin in (("crps", self.crps_margin), ("qlike", self.qlike_margin))
        ]
        found.append(
            self._paired(
                "tail_tw_crps_better",
                candidate,
                comparator,
                "tw_crps",
                tail,
                level=self.tail_alpha,
            )
        )
        for metric, tolerance in (
            ("turnover", self.turnover_tolerance),
            ("max_drawdown", self.drawdown_tolerance),
        ):
            ours, theirs = candidate.book[metric], comparator.book[metric]
            found.append(
                {
                    "name": f"{metric}_no_rise",
                    "passed": ours <= theirs + tolerance,
                    "candidate": ours,
                    "comparator": theirs,
                    "tolerance": tolerance,
                }
            )
        return found

    def _paired(self, name, candidate, comparator, metric, days, *, margin=0.0, level=None):
        return _paired_check(
            name,
            _series(candidate, metric, days),
            _series(comparator, metric, days),
            margin=margin,
            alpha=self.alpha if level is None else level,
            horizon=self.dm_horizon,
        )


@dataclass(frozen=True)
class DSimVersusDRec(_Rule):
    nominal_coverage: float
    coverage_tolerance: float

    kind: ClassVar[str] = "d_sim_vs_d_rec"
    paired_on: ClassVar[tuple[str, ...]] = ("data", "schedule")

    def __post_init__(self) -> None:
        super().__post_init__()
        self._number("nominal_coverage", above=0.0, below=1.0)
        self._number("coverage_tolerance", low=0.0, below=1.0)

    def checks(self, candidate: RunState, comparator: RunState) -> list[dict[str, Any]]:
        days = sorted(candidate.scores)
        found = [
            _paired_check(
                f"{metric}_better",
                _series(candidate, metric, days),
                _series(comparator, metric, days),
                margin=0.0,
                alpha=self.alpha,
                horizon=self.dm_horizon,
            )
            for metric in ("crps_volatility", "crps_returns")
        ]
        high = high_shift_days(dict(zip(days, _series(candidate, "ess_drop", days), strict=True)))
        ours, theirs = (_coverage(run, high) for run in (candidate, comparator))
        shortfall = max(0.0, self.nominal_coverage - ours)
        allowed = max(0.0, self.nominal_coverage - theirs) + self.coverage_tolerance
        found.append(
            {
                "name": "high_shift_coverage_no_worse",
                "passed": shortfall <= allowed,
                "candidate": ours,
                "comparator": theirs,
                "nominal_coverage": self.nominal_coverage,
                "tolerance": self.coverage_tolerance,
                "days": len(high),
            }
        )
        return found


RULES: dict[str, type[_Rule]] = {rule.kind: rule for rule in (CVersusA, DSimVersusDRec)}


def rule_from_mapping(raw: Any) -> _Rule:
    """Strict: a missing margin is refused, never filled in."""
    kind = raw.get("rule") if isinstance(raw, Mapping) else None
    if not isinstance(kind, str) or kind not in RULES:
        raise ReplayRefused("invalid_field", f"rule must be one of {sorted(RULES)}")
    cls = RULES[kind]
    body = check_fields(raw, kind, ("format", "rule", *(item.name for item in fields(cls))))
    if body.pop("format") != RULE_FORMAT:
        raise ReplayRefused("invalid_field", f"format must be {RULE_FORMAT}")
    del body["rule"]
    return cls(**body)


def pin(ledger: ReplayLedger, rule: _Rule) -> str:
    """Fix a rule by digest. Refused once any run has started."""
    return ledger.pin_rule(rule.to_dict())


def high_shift_days(ess_drop: Mapping[str, float]) -> list[str]:
    """The third of days with the largest drop in effective sample size."""
    count = len(ess_drop) // 3
    if count < 1:
        raise ReplayRefused("too_few_days", "high-shift days need at least three days")
    return sorted(sorted(ess_drop, key=lambda day: (-ess_drop[day], day))[:count])


def _series(run: RunState, metric: str, days: Sequence[str]) -> list[float]:
    try:
        return [run.scores[day][metric] for day in days]
    except KeyError:
        raise ReplayRefused("metric_missing", f"{run.run_id} has no {metric} scores") from None


def _coverage(run: RunState, days: Sequence[str]) -> float:
    covered = _series(run, "covered", days)
    if any(not 0.0 <= value <= 1.0 for value in covered):
        raise ReplayRefused("invalid_number", "covered must be between 0 and 1")
    return sum(covered) / len(covered)


def _paired_check(
    name: str,
    ours: Sequence[float],
    theirs: Sequence[float],
    *,
    margin: float,
    alpha: float,
    horizon: int,
) -> dict[str, Any]:
    """One-sided test that ``ours`` is below ``theirs + margin`` on average."""
    shifted = [value - margin for value in ours]
    gaps = [a - b for a, b in zip(shifted, theirs, strict=True)]
    check = {
        "name": name,
        "days": len(gaps),
        "mean_difference": sum(ours) / len(ours) - sum(theirs) / len(theirs),
        "margin": margin,
        "alpha": alpha,
    }
    if max(gaps) - min(gaps) <= 1e-12 * max(1.0, *map(abs, ours), *map(abs, theirs)):
        # The same gap every day: no variance to test, and none needed.
        passed = max(gaps) < 0.0
        return {**check, "passed": passed, "p_value": None, "constant_difference": True}
    try:
        result = diebold_mariano(shifted, theirs, horizon=horizon, alternative="less")
    except ValueError as error:
        raise ReplayRefused("paired_test_undefined", f"{name}: {error}") from None
    return {
        **check,
        "passed": result.p_value <= alpha,
        "p_value": result.p_value,
        "constant_difference": False,
    }


def _check_pair(rule: _Rule, candidate: RunState, comparator: RunState) -> None:
    if (candidate.contestant, comparator.contestant) != (rule.candidate, rule.comparator):
        raise ReplayRefused(
            "wrong_contestants", f"the rule compares {rule.candidate} with {rule.comparator}"
        )
    different = [
        name for name in rule.paired_on if candidate.pairing[name] != comparator.pairing[name]
    ]
    if different or candidate.closes != comparator.closes:
        raise ReplayRefused("runs_not_paired", f"the runs differ in {different or ['scored days']}")
    if len(candidate.scores) < rule.minimum_days:
        raise ReplayRefused(
            "too_few_days", f"{len(candidate.scores)} days, {rule.minimum_days} needed"
        )


def _shift_benchmark_verdict(raw: Mapping[str, Any] | None, contestant: str) -> str:
    """The shift benchmark's verdict. Other fields of its record are left alone."""
    if raw is None:
        return "not_supplied"
    if not isinstance(raw, Mapping):
        raise ReplayRefused(
            "shift_benchmark_verdict_invalid", "the shift benchmark verdict must be an object"
        )
    if raw.get("contestant") != contestant:
        raise ReplayRefused(
            "shift_benchmark_verdict_invalid",
            f"the shift benchmark verdict is not about {contestant}",
        )
    verdict = raw.get("verdict")
    if verdict not in SHIFT_BENCHMARK_VERDICTS:
        raise ReplayRefused(
            "shift_benchmark_verdict_invalid",
            f"verdict must be one of {list(SHIFT_BENCHMARK_VERDICTS)}",
        )
    return verdict


def evaluate(
    ledger: ReplayLedger,
    rule: _Rule,
    *,
    candidate_run: str,
    comparator_run: str,
    shift_benchmark_verdict: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply a pinned rule to two finished runs and record the result in the ledger.

    ``shift_benchmark_verdict`` is ``{"contestant": ..., "verdict": "cut" | "survives", ...}``. A
    cut is written to the ledger first, so leaving it out next time does not bring the contestant
    back.
    """
    if rule.digest not in ledger.pinned:
        raise ReplayRefused("rule_not_pinned", "this rule, with these margins, was never pinned")
    benchmark = _shift_benchmark_verdict(shift_benchmark_verdict, rule.candidate)
    if benchmark == "cut":
        ledger.record_cut(rule.candidate, digest_of(shift_benchmark_verdict))
    candidate = ledger.finished_run(candidate_run)
    comparator = ledger.finished_run(comparator_run)
    _check_pair(rule, candidate, comparator)
    checks = rule.checks(candidate, comparator)
    eliminated = rule.candidate in ledger.cut
    checks.append({"name": "not_cut_by_shift_benchmark", "passed": not eliminated})
    admitted = all(check["passed"] for check in checks)
    days = sorted(candidate.scores)
    body = labelled(
        {
            "format": RESULT_FORMAT,
            "verdict": "admitted_to_season" if admitted else "not_admitted",
            "rule": rule.to_dict(),
            "rule_digest": rule.digest,
            "candidate_run": candidate_run,
            "comparator_run": comparator_run,
            "evidence": {
                "candidate": candidate.evidence_digest,
                "comparator": comparator.evidence_digest,
            },
            "first_day": days[0],
            "last_day": days[-1],
            "days": len(days),
            "checks": checks,
            "shift_benchmark_verdict": "cut" if eliminated else benchmark,
            "attempts": ledger.attempts(),
            "locked_plan_digest": ledger.locked_plan_digest,
        },
        ledger.data_label,
    )
    result = {**body, "result_digest": digest_of(body)}
    ledger.record_evaluation(
        {
            "candidate_run": candidate_run,
            "comparator_run": comparator_run,
            "rule_digest": rule.digest,
            "verdict": result["verdict"],
            "result_digest": result["result_digest"],
        }
    )
    return {**result, "ledger_head": ledger.head}
