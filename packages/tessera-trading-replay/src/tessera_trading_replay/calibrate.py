"""Monitor figures measured on replayed daily differences.

A difference is ``comparator loss - contestant loss``, so above zero favours the contestant, as in
the season monitors. Every setting is a required input.

* **Clip.** ``clip_scale`` is the standard deviation of the differences; the season clips at
  ``clip_level`` times it (the design uses four).
* **Power and minimum detectable edge.** The textbook figure assumes independent days of unit
  variance and never looks at the data. Here the clipped differences' long-run standard deviation
  (Newey-West with ``hac_lags``) replaces the unit, so day-to-day correlation raises the edge
  needed. Edges are in units of ``clip_scale``; the textbook edge is reported beside it.
* **Rollback threshold.** The CUSUM level at which at most ``target_false_alarm_rate`` of the
  replayed seasons alarm, for the drop detector with reference 0 on unclipped differences. It
  takes at least ``1 / rate`` seasons. Eighteen years do not hold twenty separate 250-day seasons,
  so ``resampled_seasons`` may draw overlapping ones; ``separate_seasons`` says how many
  independent ones stand behind the figure. Overlapping seasons often share their worst stretch,
  so when that stretch falls in too many of them the rate is still out of reach and is refused.
"""

from __future__ import annotations

import statistics
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, fields
from typing import Any

from tessera_stats import (
    calibrate_cusum_threshold,
    diebold_mariano,
    group_sequential_design,
    minimum_detectable_effect,
    power,
)
from tessera_trading_replay.ledger import ReplayLedger
from tessera_trading_replay.records import (
    DATA_LABELS,
    ReplayRefused,
    check_count,
    check_digest,
    check_fields,
    check_number,
    check_replay_day,
    check_text,
    digest_of,
    labelled,
)

CALIBRATION_FORMAT = "tessera-trading-replay-calibration-v1"
DIFFERENCE = "comparator_minus_candidate_loss"
# Only real replayed data can fill a pre-registered card; synthetic figures are toys.
PROVENANCE = {"real": "replay", "synthetic": "toy"}
# The season gate card's test names and the spending rule each one uses.
TESTS = {
    "one_sided_hac_pocock": "pocock",
    "one_sided_hac_obrien_fleming": "obrien_fleming",
}


@dataclass(frozen=True)
class CalibrationSettings:
    test: str
    look_sizes: tuple[int, ...]
    alpha_slice: float
    target_power: float
    power_at_edge: float  # report the power at this edge, in units of clip_scale
    clip_level: float
    hac_lags: int
    season_length: int
    resampled_seasons: int | None  # None cuts the series into separate seasons
    resample_seed: int
    target_false_alarm_rate: float
    cusum_allowance: float

    def __post_init__(self) -> None:
        if not isinstance(self.test, str) or self.test not in TESTS:
            raise ReplayRefused("invalid_field", f"test must be one of {sorted(TESTS)}")
        looks = self.look_sizes
        if not isinstance(looks, list | tuple) or not looks:
            raise ReplayRefused("invalid_field", "look_sizes must be increasing day counts")
        for size in looks:
            check_count(size, "look size", low=2)
        if any(later <= earlier for earlier, later in zip(looks, looks[1:], strict=False)):
            raise ReplayRefused("invalid_field", "look_sizes must be increasing day counts")
        object.__setattr__(self, "look_sizes", tuple(looks))
        for name in ("alpha_slice", "target_power", "target_false_alarm_rate"):
            self._number(name, above=0.0, below=1.0)
        self._number("power_at_edge", low=0.0)
        self._number("clip_level", above=0.0)
        self._number("cusum_allowance", low=0.0)
        check_count(self.hac_lags, "hac_lags", low=0)
        check_count(self.season_length, "season_length", low=2)
        check_count(self.resample_seed, "resample_seed", low=0)
        if self.resampled_seasons is not None:
            check_count(self.resampled_seasons, "resampled_seasons", low=1)

    def _number(self, name: str, **bounds: float) -> None:
        object.__setattr__(self, name, check_number(getattr(self, name), name, **bounds))

    @classmethod
    def from_mapping(cls, raw: Any) -> CalibrationSettings:
        return cls(**check_fields(raw, "settings", [item.name for item in fields(cls)]))

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "look_sizes": list(self.look_sizes)}


def calibrate_series(differences: Sequence[float], settings: CalibrationSettings) -> dict[str, Any]:
    """The figures for one series of daily differences, with no claim about where it came from."""
    series = [check_number(value, "difference") for value in differences]
    if len(series) <= max(2, settings.hac_lags + 1):
        raise ReplayRefused("too_few_days", "the series is too short to calibrate on")
    scale = statistics.stdev(series)
    if scale <= 0.0:
        raise ReplayRefused("no_variation", "the daily differences do not vary")
    cap = settings.clip_level * scale
    clipped = [max(-cap, min(cap, value)) for value in series]
    try:
        # Against zeros, the uncorrected standard error is the Newey-West one of the mean.
        error = diebold_mariano(
            clipped, [0.0] * len(clipped), horizon=settings.hac_lags + 1, hln_correction=False
        ).standard_error
        ratio = error * len(clipped) ** 0.5 / scale
        design = group_sequential_design(
            alpha=settings.alpha_slice,
            look_sizes=settings.look_sizes,
            spending=TESTS[settings.test],
            alternative="greater",
        )
        textbook = minimum_detectable_effect(design, target_power=settings.target_power)
        overall, first = power(design, effect=settings.power_at_edge / ratio)
    except (ValueError, RuntimeError, ZeroDivisionError) as problem:
        raise ReplayRefused("power_calibration_refused", str(problem)) from None
    edge = textbook * ratio
    if edge <= 0.0:
        raise ReplayRefused(
            "power_calibration_refused", "target_power is no higher than the false-positive rate"
        )
    return {
        "days": len(series),
        "mean": statistics.fmean(series),
        "clip": {
            "clip_level": settings.clip_level,
            "clip_scale": scale,
            "days_clipped": sum(abs(value) > cap for value in series),
        },
        "power": {
            "minimum_detectable_edge": edge,
            "textbook_minimum_detectable_edge": textbook,
            "long_run_ratio": ratio,
            "target_power": settings.target_power,
            "power_at_edge": {
                "edge": settings.power_at_edge,
                "overall": overall,
                "first_look": first,
            },
            "bounds": list(design.bounds),
        },
        "rollback": _rollback(series, scale, settings),
    }


def _rollback(series: list[float], scale: float, settings: CalibrationSettings) -> dict[str, Any]:
    target = settings.target_false_alarm_rate
    try:
        found = calibrate_cusum_threshold(
            series,
            target_far=target,
            allowance=settings.cusum_allowance,
            scale=scale,
            target=0.0,
            side="lower",
            season_length=settings.season_length,
            n_seasons=settings.resampled_seasons,
            seed=settings.resample_seed,
        )
    except ValueError as problem:
        raise ReplayRefused("cusum_calibration_refused", str(problem)) from None
    if found.empirical_far > target or found.threshold <= 0.0:
        raise ReplayRefused(
            "cusum_calibration_refused",
            f"{found.n_seasons} replayed seasons cannot hold false alarms to {target:g}",
        )
    return {
        "threshold": found.threshold,
        "scale": found.scale,
        "allowance": found.allowance,
        "side": found.side,
        "seasons": found.n_seasons,
        "season_length": settings.season_length,
        "overlapping": settings.resampled_seasons is not None,
        "separate_seasons": len(series) // settings.season_length,
        "target_false_alarm_rate": target,
        "false_alarm_rate": found.empirical_far,
    }


def replay_differences(
    ledger: ReplayLedger, *, candidate_run: str, comparator_run: str, metric: str
) -> dict[str, float]:
    """``comparator - candidate`` loss for each decision day of two finished, paired runs."""
    candidate = ledger.finished_run(candidate_run)
    comparator = ledger.finished_run(comparator_run)
    if candidate.contestant == comparator.contestant:
        raise ReplayRefused("wrong_contestants", "the two runs are of the same contestant")
    if candidate.closes != comparator.closes or any(
        candidate.pairing[name] != comparator.pairing[name] for name in ("data", "schedule")
    ):
        raise ReplayRefused("runs_not_paired", "the runs differ in data, schedule or scored days")
    days = sorted(candidate.scores)
    if any(metric not in run.scores[days[0]] for run in (candidate, comparator)):
        raise ReplayRefused("metric_missing", f"both runs need {metric} scores")
    return {day: comparator.scores[day][metric] - candidate.scores[day][metric] for day in days}


def calibrate(
    ledger: ReplayLedger,
    settings: CalibrationSettings,
    *,
    candidate_run: str,
    comparator_run: str,
    metric: str,
) -> dict[str, Any]:
    """Calibrate on two runs of a ledger, which supplies the dates, data label and plan."""
    check_text(metric, "metric")
    series = replay_differences(
        ledger, candidate_run=candidate_run, comparator_run=comparator_run, metric=metric
    )
    days = list(series)
    body = labelled(
        {
            "format": CALIBRATION_FORMAT,
            "provenance": PROVENANCE[ledger.data_label],
            "settings": settings.to_dict(),
            "metric": metric,
            "difference": DIFFERENCE,
            "candidate": ledger.run(candidate_run).contestant,
            "comparator": ledger.run(comparator_run).contestant,
            "candidate_run": candidate_run,
            "comparator_run": comparator_run,
            "first_day": days[0],
            "last_day": days[-1],
            "series_digest": digest_of(series),
            "figures": calibrate_series(list(series.values()), settings),
            "attempts": ledger.attempts(),
            "locked_plan_digest": ledger.locked_plan_digest,
            "ledger_head": ledger.head,
        },
        ledger.data_label,
    )
    return {**body, "calibration_digest": digest_of(body)}


_RECORD = (
    "format",
    "provenance",
    "settings",
    "metric",
    "difference",
    "candidate",
    "comparator",
    "candidate_run",
    "comparator_run",
    "first_day",
    "last_day",
    "series_digest",
    "figures",
    "attempts",
    "locked_plan_digest",
    "ledger_head",
    *labelled({}, "synthetic"),
)
_FIGURES = ("days", "mean", "clip", "power", "rollback")
_CLIP = ("clip_level", "clip_scale", "days_clipped")
_POWER = (
    "minimum_detectable_edge",
    "textbook_minimum_detectable_edge",
    "long_run_ratio",
    "target_power",
    "power_at_edge",
    "bounds",
)
_ROLLBACK = (
    "threshold",
    "scale",
    "allowance",
    "side",
    "seasons",
    "season_length",
    "overlapping",
    "separate_seasons",
    "target_false_alarm_rate",
    "false_alarm_rate",
)


def check_calibration(raw: Mapping[str, Any]) -> dict[str, Any]:
    """A well-formed calibration record whose digest and labels agree with its content.

    The digest has no key, so anyone can recompute it. The labels are therefore checked against
    each other too: ``replay`` goes only with ``real`` data and a locked plan digest. A record
    rewritten consistently throughout still passes; only calibrating again from the ledger, as the
    command line does, rules that out.
    """
    if not isinstance(raw, Mapping) or raw.get("format") != CALIBRATION_FORMAT:
        raise ReplayRefused("calibration_invalid", f"format must be {CALIBRATION_FORMAT}")
    body = {key: value for key, value in raw.items() if key != "calibration_digest"}
    try:
        if digest_of(body) != raw.get("calibration_digest"):
            raise ReplayRefused(
                "calibration_invalid", "the calibration was changed after it was made"
            )
        check_fields(body, "the calibration", _RECORD)
        _check_labels(body)
        _check_content(body)
    except ReplayRefused as refused:
        if refused.code == "calibration_invalid":
            raise
        raise ReplayRefused("calibration_invalid", str(refused)) from None
    except OverflowError:
        raise ReplayRefused("calibration_invalid", "a number is too large") from None
    return body


def _check_labels(body: Mapping[str, Any]) -> None:
    label, plan = body["data_label"], body["locked_plan_digest"]
    if label not in DATA_LABELS:
        raise ReplayRefused("invalid_field", f"data_label must be one of {list(DATA_LABELS)}")
    if body["provenance"] != PROVENANCE[label]:
        raise ReplayRefused(
            "invalid_field", f"{label} data has provenance {PROVENANCE[label]} and no other"
        )
    if any(body[name] != value for name, value in labelled({}, label).items()):
        raise ReplayRefused("invalid_field", f"the labels are not those of {label} data")
    if label == "real" or plan is not None:
        check_digest(plan, "locked_plan_digest")


def _check_content(body: Mapping[str, Any]) -> None:
    CalibrationSettings.from_mapping(body["settings"])
    for name in ("metric", "candidate", "comparator", "candidate_run", "comparator_run"):
        check_text(body[name], name)
    if body["difference"] != DIFFERENCE:
        raise ReplayRefused("invalid_field", f"difference must be {DIFFERENCE}")
    for name in ("first_day", "last_day"):
        check_replay_day(body[name], name)
    for name in ("series_digest", "ledger_head"):
        check_digest(body[name], name)
    attempts = check_fields(body["attempts"], "attempts", ("total", "by_contestant"))
    check_count(attempts["total"], "attempts total", low=1)
    if not isinstance(attempts["by_contestant"], Mapping):
        raise ReplayRefused("invalid_field", "attempts by_contestant must be an object")

    figures = check_fields(body["figures"], "figures", _FIGURES)
    check_count(figures["days"], "days", low=3)
    check_number(figures["mean"], "mean")
    clip = check_fields(figures["clip"], "clip", _CLIP)
    check_count(clip["days_clipped"], "days_clipped", low=0)
    power_figures = check_fields(figures["power"], "power", _POWER)
    at_edge = check_fields(
        power_figures["power_at_edge"], "power_at_edge", ("edge", "overall", "first_look")
    )
    if not isinstance(power_figures["bounds"], list | tuple):
        raise ReplayRefused("invalid_field", "bounds must be a list")
    for value in (*at_edge.values(), *power_figures["bounds"]):
        check_number(value, "a power figure")
    rollback = check_fields(figures["rollback"], "rollback", _ROLLBACK)
    for name in ("seasons", "season_length"):
        check_count(rollback[name], name, low=1)
    check_count(rollback["separate_seasons"], "separate_seasons", low=0)
    if rollback["side"] != "lower" or not isinstance(rollback["overlapping"], bool):
        raise ReplayRefused("invalid_field", "rollback side or overlapping is not valid")
    check_number(rollback["allowance"], "allowance", low=0.0)
    for name in ("target_false_alarm_rate", "false_alarm_rate"):
        check_number(rollback[name], name, low=0.0, high=1.0)
    positive = {
        **{name: clip[name] for name in ("clip_level", "clip_scale")},
        **{name: power_figures[name] for name in _POWER[:4]},
        **{name: rollback[name] for name in ("threshold", "scale")},
    }
    for name, value in positive.items():
        check_number(value, name, above=0.0)
