"""The scenario library: named crises and rule-picked surprise days, pinned by digest.

Four kinds, each with a fixed meaning:

* ``march_2020``: by default 2020-02-19 (the market peak) to 2020-03-23 (the low);
* ``rate_shock_2022``: by default 2022-01-03 to 2022-10-14, the first session of the year to the
  week of the October low;
* ``flash_crash_triple_cost``: trading costs times three, over a window or a whole tape;
* ``surprise_days``: the sessions a fixed rule picks from scored days, never a hand-made list.

A dated window may be moved, but must still contain its crisis' anchor day, so a quiet month
cannot carry the name.

**Pinning.** ``library_digest`` is the SHA-256 of the library's canonical content, so any edit,
such as one more surprise day, is refused on load. The digest inside a file cannot stop someone
who edits the file and pins it again: keep the digest elsewhere too and pass it as
``expected_digest`` (the command line requires it, as ``--library-digest``).

A surprise selection also records its rule, how many days each fold had and the digest of the
scored days. Loading checks only that these agree with each other, so a re-pinned file that also
raises its counts, or swaps one day for another, still loads. Two things catch that: the digest
kept elsewhere, and :func:`verify_selection`, which reruns the rule on the scored days.

**Holdout.** A window or a scored day on or after 2023-01-01 is refused.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from ._common import StressRefused, fields, number, session, share_of, text, whole
from .record import RESAMPLED, digest, parse_json
from .tape import Tape

LIBRARY_FORMAT = "tessera-trading-stress-library-v1"
MARCH_2020 = "march_2020"
RATE_SHOCK_2022 = "rate_shock_2022"
FLASH_CRASH = "flash_crash_triple_cost"
SURPRISE_DAYS = "surprise_days"

DEFAULT_WINDOWS = {
    MARCH_2020: ("2020-02-19", "2020-03-23"),
    RATE_SHOCK_2022: ("2022-01-03", "2022-10-14"),
}
#: A severe session inside each crisis, which its window must contain.
ANCHOR_DAYS = {MARCH_2020: "2020-03-16", RATE_SHOCK_2022: "2022-06-13"}
#: What each kind does to trading costs. Not a parameter.
COST_MULTIPLIERS = {MARCH_2020: 1.0, RATE_SHOCK_2022: 1.0, FLASH_CRASH: 3.0, SURPRISE_DAYS: 1.0}

SURPRISE_RULE = "top_fraction_per_fold"
DEFAULT_SURPRISE_FRACTION = 0.01
MAX_SURPRISE_FRACTION = 0.1
#: How far a tape's first and last session may sit inside a window's ends: a long weekend.
COVERAGE_SLACK_DAYS = 4


# -- surprise days --------------------------------------------------------------------------


@dataclass(frozen=True)
class ScoredDay:
    """One session's surprise score, such as a daily mean of tail surprises, in one fold."""

    date: str
    score: float
    fold: str = "all"

    def __post_init__(self) -> None:
        session(self.date, "a scored day")
        object.__setattr__(self, "score", number(self.score, f"score of {self.date}"))
        text(self.fold, "fold")

    def as_dict(self) -> dict[str, Any]:
        return {"fold": self.fold, "date": self.date, "score": self.score}


@dataclass(frozen=True)
class SurpriseSelection:
    """What the rule picked, and enough about its input to check that."""

    fraction: float
    source_digest: str
    source_counts: Mapping[str, int]
    picked: tuple[ScoredDay, ...]
    rule: str = SURPRISE_RULE

    def __post_init__(self) -> None:
        if self.rule != SURPRISE_RULE:
            raise StressRefused("surprise_rule_unknown", f"the only rule is {SURPRISE_RULE}")
        fraction = number(self.fraction, "fraction", above=0.0, high=MAX_SURPRISE_FRACTION)
        object.__setattr__(self, "fraction", fraction)
        _check_digest(self.source_digest, "source_digest")
        if not isinstance(self.source_counts, Mapping) or not self.source_counts:
            raise StressRefused("selection_invalid", "source_counts must name every fold")
        picked: dict[str, int] = dict.fromkeys(self.source_counts, 0)
        for day in self.picked:
            if day.fold not in picked:
                raise StressRefused("selection_invalid", f"{day.date} is in no source fold")
            picked[day.fold] += 1
        for fold, count in self.source_counts.items():
            whole(count, f"source_counts[{fold!r}]", low=1)
            if picked[fold] != share_of(fraction, count):
                raise StressRefused(
                    "selection_not_from_rule",
                    f"fold {fold!r} lists {picked[fold]} days; the rule picks "
                    f"{share_of(fraction, count)} of {count}",
                )
        if self.picked != _ordered(self.picked) or len(
            {(day.fold, day.date) for day in self.picked}
        ) != len(self.picked):
            raise StressRefused("selection_not_from_rule", "days are repeated or out of rule order")

    @property
    def days(self) -> tuple[str, ...]:
        """The sessions picked in any fold, in date order."""
        return tuple(sorted({day.date for day in self.picked}))

    def as_dict(self) -> dict[str, Any]:
        return {
            "rule": self.rule,
            "fraction": self.fraction,
            "source_digest": self.source_digest,
            "source_counts": dict(self.source_counts),
            "picked": [day.as_dict() for day in self.picked],
        }


def _ordered(days: Iterable[ScoredDay]) -> tuple[ScoredDay, ...]:
    return tuple(sorted(days, key=lambda day: (day.fold, -day.score, day.date)))


def _scored(rows: Iterable[Any]) -> tuple[ScoredDay, ...]:
    found = []
    for row in rows:
        if isinstance(row, Mapping):
            row = ScoredDay(**fields(row, "a scored day", {"date", "score", "fold"}, _DAY))
        elif isinstance(row, (tuple, list)) and len(row) in (2, 3):
            row = ScoredDay(*row)
        elif not isinstance(row, ScoredDay):
            raise StressRefused("scored_day_invalid", "a scored day is (date, score[, fold])")
        found.append(row)
    if not found:
        raise StressRefused("no_scored_days", "at least one scored day is required")
    if len({(day.fold, day.date) for day in found}) != len(found):
        raise StressRefused("scored_day_repeated", "a fold scores the same day twice")
    return _ordered(found)


_DAY = {"date", "score"}


def select_surprise_days(
    rows: Iterable[Any], *, fraction: float = DEFAULT_SURPRISE_FRACTION
) -> SurpriseSelection:
    """The highest-scored ``fraction`` of each fold's days, rounded up; ties go to the earlier day.

    ``rows`` are :class:`ScoredDay`, ``(date, score)`` or ``(date, score, fold)``, in any order.
    """
    number(fraction, "fraction", above=0.0, high=MAX_SURPRISE_FRACTION)
    days = _scored(rows)
    folds: dict[str, list[ScoredDay]] = {}
    for day in days:
        folds.setdefault(day.fold, []).append(day)
    return SurpriseSelection(
        fraction=float(fraction),
        source_digest=digest([day.as_dict() for day in days]),
        source_counts={fold: len(members) for fold, members in folds.items()},
        picked=tuple(
            day for members in folds.values() for day in members[: share_of(fraction, len(members))]
        ),
    )


def verify_selection(selection: SurpriseSelection, rows: Iterable[Any]) -> None:
    """Refuse unless the fixed rule, run again on ``rows``, gives exactly this selection."""
    again = select_surprise_days(rows, fraction=selection.fraction)
    if again.source_digest != selection.source_digest:
        raise StressRefused("selection_source_mismatch", "these are not the days it was made from")
    if again != selection:
        raise StressRefused("selection_not_from_rule", "the rule picks other days")


# -- scenarios ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Scenario:
    kind: str
    name: str = ""  # defaults to ``kind``
    start: str | None = None
    end: str | None = None
    selection: SurpriseSelection | None = None

    def __post_init__(self) -> None:
        if self.kind not in COST_MULTIPLIERS:
            raise StressRefused("scenario_kind_unknown", f"{self.kind!r} is not a scenario kind")
        object.__setattr__(self, "name", text(self.name or self.kind, "scenario name"))
        if (self.start is None) != (self.end is None):
            raise StressRefused("window_invalid", f"{self.name}: a window has a start and an end")
        if self.start is not None and self.end is not None:
            session(self.start, f"{self.name} start")
            session(self.end, f"{self.name} end")
            if self.end < self.start:
                raise StressRefused("window_invalid", f"{self.name} ends before it starts")
        if self.kind in ANCHOR_DAYS:
            if self.start is None or self.end is None:
                raise StressRefused("window_invalid", f"{self.name} needs a window")
            if not self.start <= ANCHOR_DAYS[self.kind] <= self.end:
                raise StressRefused(
                    "window_invalid", f"{self.name} must contain {ANCHOR_DAYS[self.kind]}"
                )
        if (self.kind == SURPRISE_DAYS) != (self.selection is not None):
            raise StressRefused(
                "scenario_invalid", f"{self.name}: a selection goes with {SURPRISE_DAYS} only"
            )
        if self.kind == SURPRISE_DAYS and self.start is not None:
            raise StressRefused("scenario_invalid", f"{self.name}: surprise days have no window")

    @property
    def cost_multiplier(self) -> float:
        return COST_MULTIPLIERS[self.kind]

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "kind": self.kind,
            "cost_multiplier": self.cost_multiplier,
        }
        if self.start is not None:
            out |= {"start": self.start, "end": self.end}
        if self.selection is not None:
            out["selection"] = self.selection.as_dict()
        return out


def dated_scenario(kind: str) -> Scenario:
    """``march_2020`` or ``rate_shock_2022`` on its default window."""
    if kind not in DEFAULT_WINDOWS:
        raise StressRefused("scenario_kind_unknown", f"{kind!r} has no default window")
    return Scenario(kind, start=DEFAULT_WINDOWS[kind][0], end=DEFAULT_WINDOWS[kind][1])


def flash_crash(start: str | None = None, end: str | None = None, *, name: str = "") -> Scenario:
    """Tripled costs over a window, or over a whole tape when no window is given."""
    return Scenario(FLASH_CRASH, name, start, end)


def surprise_scenario(
    rows: Iterable[Any], *, fraction: float = DEFAULT_SURPRISE_FRACTION
) -> Scenario:
    return Scenario(SURPRISE_DAYS, selection=select_surprise_days(rows, fraction=fraction))


def default_scenarios() -> tuple[Scenario, ...]:
    """Both dated crises, and March 2020 again at three times the cost."""
    return (
        dated_scenario(MARCH_2020),
        dated_scenario(RATE_SHOCK_2022),
        flash_crash(*DEFAULT_WINDOWS[MARCH_2020]),
    )


# -- the pinned library ---------------------------------------------------------------------


@dataclass(frozen=True)
class ScenarioLibrary:
    scenarios: tuple[Scenario, ...]
    library_digest: str

    def __getitem__(self, name: str) -> Scenario:
        for scenario in self.scenarios:
            if scenario.name == name:
                return scenario
        raise KeyError(name)


def library_digest(content: Mapping[str, Any]) -> str:
    """The digest of a library's content, ignoring any digest it already carries."""
    return digest({key: value for key, value in content.items() if key != "library_digest"})


def pin_library(scenarios: Sequence[Scenario]) -> dict[str, Any]:
    """The JSON content of a library, with its digest."""
    names = [scenario.name for scenario in scenarios]
    if not names or len(set(names)) != len(names):
        raise StressRefused("library_invalid", "a library needs scenarios with distinct names")
    content = {
        "format": LIBRARY_FORMAT,
        "scenarios": [scenario.as_dict() for scenario in scenarios],
    }
    return {**content, "library_digest": library_digest(content)}


def parse_library(content: Any, *, expected_digest: str | None = None) -> ScenarioLibrary:
    """A library from its JSON content. The digest is checked before anything is read."""
    names = {"format", "scenarios", "library_digest"}
    found = fields(content, "library", names, names)
    actual = library_digest(found)
    pins = [found["library_digest"]] + ([] if expected_digest is None else [expected_digest])
    for pin in pins:
        if _check_digest(pin, "library_digest") != actual:
            raise StressRefused(
                "library_digest_mismatch", "the library is not the one that was pinned"
            )
    if found["format"] != LIBRARY_FORMAT:
        raise StressRefused("library_invalid", f"format must be {LIBRARY_FORMAT}")
    if not isinstance(found["scenarios"], list):
        raise StressRefused("library_invalid", "scenarios must be a list")
    scenarios = tuple(_scenario(value) for value in found["scenarios"])
    if pin_library(scenarios)["library_digest"] != actual:
        raise StressRefused("library_invalid", "the library is not in its canonical form")
    return ScenarioLibrary(scenarios, actual)


def load_library(path: str | Path, *, expected_digest: str | None = None) -> ScenarioLibrary:
    return parse_library(parse_json(Path(path).read_text("utf-8")), expected_digest=expected_digest)


def _check_digest(value: Any, name: str) -> str:
    if not isinstance(value, str) or len(value) != 64 or set(value) - set("0123456789abcdef"):
        raise StressRefused("digest_invalid", f"{name} must be 64 lower-case hex digits")
    return value


def _scenario(value: Any) -> Scenario:
    known = {"name", "kind", "cost_multiplier", "start", "end", "selection"}
    found = fields(value, "a scenario", known, {"name", "kind", "cost_multiplier"})
    multiplier = found.pop("cost_multiplier")
    if found.get("selection") is not None:
        names = {"rule", "fraction", "source_digest", "source_counts", "picked"}
        chosen = fields(found["selection"], "selection", names, names)
        if not isinstance(chosen["picked"], list):
            raise StressRefused("selection_invalid", "picked must be a list")
        day = {"fold", "date", "score"}
        chosen["picked"] = tuple(
            ScoredDay(**fields(item, "a picked day", day, day)) for item in chosen["picked"]
        )
        found["selection"] = SurpriseSelection(**chosen)
    if not isinstance(found["kind"], str):
        raise StressRefused("scenario_kind_unknown", "kind must be a string")
    scenario = Scenario(**found)
    if number(multiplier, "cost_multiplier") != scenario.cost_multiplier:
        raise StressRefused(
            "cost_multiplier_fixed", f"{scenario.kind} is always {scenario.cost_multiplier:g}"
        )
    return scenario


# -- slicing --------------------------------------------------------------------------------


def slice_tape(tape: Tape, scenario: Scenario) -> Tape:
    """The sessions of ``tape`` that ``scenario`` is about.

    Refused when the tape does not reach both ends of the window (give or take a long weekend) or
    lacks a surprise day, and when it is resampled, since its dates no longer say what happened.
    """
    if scenario.kind == FLASH_CRASH and scenario.start is None:
        return tape
    if tape.origin == RESAMPLED:
        raise StressRefused("dates_not_historical", "a resampled tape has no historical dates")
    if scenario.selection is not None:
        days = set(scenario.selection.days)
        if missing := sorted(days - set(tape.sessions)):
            raise StressRefused("scenario_not_covered", f"the tape has no session {missing[0]}")
        return Tape(tuple(r for r in tape.rows if r.session in days), tape.kind, tape.origin)
    start, end = str(scenario.start), str(scenario.end)
    rows = tuple(row for row in tape.rows if start <= row.session <= end)
    if (
        not rows
        or _days_between(start, rows[0].session) > COVERAGE_SLACK_DAYS
        or _days_between(rows[-1].session, end) > COVERAGE_SLACK_DAYS
    ):
        raise StressRefused("scenario_not_covered", f"the tape does not span {start} to {end}")
    return Tape(rows, tape.kind, tape.origin)


def _days_between(first: str, last: str) -> int:
    return (date.fromisoformat(last) - date.fromisoformat(first)).days
