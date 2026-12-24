"""The one event order for every contestant: predict, mature, score, then update.

:class:`RunState` is the state machine. The ledger folds every entry through it, both when an
entry is written and when a file is read back, so a ledger that verifies also kept the order.
:func:`run_replay` drives a contestant's callables through it.

A label closes on the last day of its time window, which must be later than the decision day. On
one day the prediction comes first; labels closing that day mature after it and can only affect
the next prediction. A label window that runs into the sealed 2023+ window is refused, so the last
decision days of 2022 drop out for longer horizons.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from tessera_trading_replay.records import (
    ReplayRefused,
    check_digest,
    check_fields,
    check_number,
    check_replay_day,
    check_text,
    digest_of,
    frozen_copy,
)

if TYPE_CHECKING:
    from tessera_trading_replay.ledger import ReplayLedger

EVENTS = ("predicted", "matured", "scored", "updated")


@dataclass(frozen=True)
class Step:
    """One prediction: made on ``decision_day``, its label window ends on ``label_closes``."""

    decision_day: str
    label_closes: str

    def __post_init__(self) -> None:
        check_replay_day(self.decision_day, "decision_day")
        check_replay_day(self.label_closes, "label_closes")
        if self.label_closes <= self.decision_day:
            raise ReplayRefused(
                "label_window_invalid",
                f"the label of {self.decision_day} must close on a later day",
            )


def check_steps(steps: Iterable[Step | Mapping[str, Any]]) -> tuple[Step, ...]:
    """Steps in strictly increasing decision-day order."""
    found = tuple(
        step
        if isinstance(step, Step)
        else Step(**check_fields(step, "step", ("decision_day", "label_closes")))
        for step in steps
    )
    if not found:
        raise ReplayRefused("schedule_invalid", "a schedule needs at least one step")
    for earlier, later in zip(found, found[1:], strict=False):
        if later.decision_day <= earlier.decision_day:
            raise ReplayRefused("schedule_invalid", "decision days must be strictly increasing")
    return found


def schedule_digest(steps: Iterable[Step | Mapping[str, Any]]) -> str:
    return digest_of([[s.decision_day, s.label_closes] for s in check_steps(steps)])


def planned_days(steps: Iterable[Step | Mapping[str, Any]]) -> list[dict[str, Any]]:
    """For each day with an event: whether it predicts, and which decision days mature on it."""
    checked = check_steps(steps)
    decisions = {step.decision_day for step in checked}
    closing: dict[str, list[str]] = {}
    for step in checked:
        closing.setdefault(step.label_closes, []).append(step.decision_day)
    return [
        {"day": day, "predict": day in decisions, "mature": closing.get(day, [])}
        for day in sorted(decisions | set(closing))
    ]


@dataclass
class RunState:
    """What one run has done so far. Each method checks everything before it changes anything."""

    run_id: str
    contestant: str
    settings_digest: str
    pairing: dict[str, str]
    weights_digest: str
    day: str = ""
    phase: int = 0
    closes: dict[str, str] = field(default_factory=dict)
    matured: set[str] = field(default_factory=set)
    scores: dict[str, dict[str, float]] = field(default_factory=dict)
    updates: int = 0
    finished: bool = False
    book: dict[str, float] | None = None

    def apply(self, event: str, body: Mapping[str, Any]) -> None:
        phase = EVENTS.index(event)
        day = check_replay_day(body["day"], "day")
        if self.finished:
            raise ReplayRefused("run_finished", f"{self.run_id} takes no more events")
        if (day, phase) < (self.day, self.phase):
            raise ReplayRefused(
                "event_out_of_order",
                f"{event} on {day} after {EVENTS[self.phase]} on {self.day}; "
                "the order is predict, mature, score, update",
            )
        getattr(self, f"_{event}")(day, body)
        self.day, self.phase = day, phase

    def _predicted(self, day: str, body: Mapping[str, Any]) -> None:
        step = Step(day, body["label_closes"])
        check_digest(body["prediction_digest"], "prediction_digest")
        if body["weights_digest"] != self.weights_digest:
            raise ReplayRefused(
                "weights_version_mismatch", f"the prediction of {day} is not by the current weights"
            )
        if day in self.closes:
            raise ReplayRefused("already_predicted", f"{day} already has a prediction")
        self.closes[day] = step.label_closes

    def _decision(self, body: Mapping[str, Any]) -> str:
        decision = check_replay_day(body["decision_day"], "decision_day")
        if decision not in self.closes:
            raise ReplayRefused(
                "prediction_not_fingerprinted", f"no prediction was recorded for {decision}"
            )
        return decision

    def _matured(self, day: str, body: Mapping[str, Any]) -> None:
        decision = self._decision(body)
        check_digest(body["outcome_digest"], "outcome_digest")
        if day < self.closes[decision]:
            raise ReplayRefused(
                "label_window_open",
                f"the label of {decision} closes on {self.closes[decision]}, not by {day}",
            )
        if decision in self.matured:
            raise ReplayRefused("already_matured", f"the label of {decision} already matured")
        self.matured.add(decision)

    def _scored(self, day: str, body: Mapping[str, Any]) -> None:
        decision = self._decision(body)
        if decision not in self.matured:
            raise ReplayRefused("label_not_matured", f"the label of {decision} has not matured")
        if decision in self.scores:
            raise ReplayRefused("already_scored", f"{decision} already has a score")
        scores = body["scores"]
        if not isinstance(scores, Mapping) or not scores:
            raise ReplayRefused("invalid_field", "scores must be a non-empty object")
        found = {
            check_text(name, "metric"): check_number(value, name) for name, value in scores.items()
        }
        if self.scores and set(found) != set(next(iter(self.scores.values()))):
            raise ReplayRefused("metrics_changed", "every day of a run needs the same metrics")
        self.scores[decision] = found

    def _updated(self, day: str, body: Mapping[str, Any]) -> None:
        labels = body["labels"]
        if not isinstance(labels, list) or not labels:
            raise ReplayRefused("invalid_field", "an update names the labels it used")
        for label in labels:
            decision = check_replay_day(label, "update label")
            if decision not in self.matured:
                raise ReplayRefused(
                    "unmatured_label_refused",
                    f"the update of {day} uses the label of {decision}, which has not matured",
                )
            if decision not in self.scores:
                raise ReplayRefused(
                    "label_not_scored", f"{decision} must be scored before an update uses it"
                )
        if labels != sorted(set(labels)):
            raise ReplayRefused("invalid_field", "update labels must be sorted and unique")
        check_digest(body["sample_weights_digest"], "sample_weights_digest")
        self.weights_digest = check_digest(body["weights_digest"], "weights_digest")
        self.updates += 1

    def finish(self, book: Mapping[str, Any] | None) -> None:
        if self.finished:
            raise ReplayRefused("run_finished", f"{self.run_id} is already finished")
        open_days = sorted(set(self.closes) - set(self.scores))
        if open_days or not self.scores:
            raise ReplayRefused(
                "run_incomplete", f"{len(open_days)} predictions have no score; none may be dropped"
            )
        if book is not None:
            fields = check_fields(book, "book", ("turnover", "max_drawdown"))
            book = {name: check_number(fields[name], name, low=0.0) for name in sorted(fields)}
        self.book = book
        self.finished = True

    @property
    def evidence_digest(self) -> str:
        return digest_of(
            {
                "contestant": self.contestant,
                "settings_digest": self.settings_digest,
                "pairing": self.pairing,
                "label_closes": self.closes,
                "scores": self.scores,
                "book": self.book,
            }
        )


def run_replay(
    ledger: ReplayLedger,
    *,
    contestant: str,
    settings: Mapping[str, Any],
    pairing: Mapping[str, str],
    initial_weights_digest: str,
    steps: Iterable[Step | Mapping[str, Any]],
    predict: Callable[[str], Any],
    outcome: Callable[[str], Any],
    score: Callable[[Any, Any], Mapping[str, float]],
    update: Callable[[str, list[dict[str, Any]]], Mapping[str, Any] | None] | None,
) -> str:
    """Replay one contestant and return its run id. The run still needs ``ledger.finish_run``.

    ``predict(day)`` returns any JSON value. ``outcome(decision_day)`` is called only after that
    day's prediction is in the ledger and its label window has closed. ``score(prediction,
    outcome)`` returns the day's metrics. ``update(day, matured)`` gets the labels that closed
    that day and returns None for no change, or ``{"weights_digest": ..., "sample_weights":
    {decision_day: weight}}`` naming every label it used; naming one that has not matured is
    refused. ``update=None`` is a frozen contestant.

    ``pairing`` holds the digests of the architecture, data and seeds; the schedule's is added.
    """
    checked = check_steps(steps)
    closes = {step.decision_day: step.label_closes for step in checked}
    run_id = ledger.start_run(
        contestant=contestant,
        settings=settings,
        pairing={**pairing, "schedule": schedule_digest(checked)},
        weights_digest=initial_weights_digest,
    )
    pending: dict[str, Any] = {}
    for planned in planned_days(checked):
        day = planned["day"]
        if planned["predict"]:
            # Frozen, so what is scored later is what was fingerprinted.
            prediction = frozen_copy(predict(day))
            ledger.predict(run_id, day, closes[day], prediction)
            pending[day] = prediction
        matured = []
        for decision in planned["mature"]:
            truth = frozen_copy(outcome(decision))
            ledger.mature(run_id, day, decision, truth)
            matured.append(
                {
                    "decision_day": decision,
                    "label_closes": day,
                    "prediction": pending.pop(decision),
                    "outcome": truth,
                }
            )
        for record in matured:
            scores = frozen_copy(score(record["prediction"], record["outcome"]))
            ledger.score(run_id, day, record["decision_day"], scores)
            record["scores"] = scores
        if matured and update is not None:
            change = update(day, matured)
            if change is not None:
                fields = check_fields(change, "update", ("weights_digest", "sample_weights"))
                ledger.update(run_id, day, **fields)
    return run_id
