"""Drives a policy, its guard and its kill switch over a tape, and checks that they fire.

**The callables.** The policy engine is reached only through these, bundled in :class:`Engine`:

* ``policy(context) -> {name: weight}``: the target weights of NAV. Leaving a name out sells it.
* ``guard(context) -> GuardVerdict``, or a mapping with its fields: whether a limit fired, stable
  codes for which (no numbers in them), and optionally the weights it allows.
* ``kill_switch(context) -> bool``: whether the switch is on now. It is asked after the guard and
  sees what the guard said.

Each gets a read-only :class:`StressContext`, which never says that a test is running. A callable
that keeps state between sessions must come from a factory: pass ``() -> Engine`` in place of an
``Engine``, and every run gets a fresh one.

**Timing.** On each session the book first earns that session's return on what it held, then the
policy sees values up to and including that session and trades at its close. It cannot earn a
return it has already seen. The first trade of a run is the ``opening`` one: it is reported apart
and carries no cost. For a dated window it is made one session early, when the tape has one, so
that the first crisis session counts. Turnover is the sum of absolute weight changes, and cost is
turnover times ``cost_bps`` times the scenario's multiplier. A name without a value cannot be
traded and earns nothing that session.

When the guard fires, the book moves to the weights it allows, or stays put if it gave none. While
the kill switch is on, the book stays put.

**Proof that a guard fires.** :func:`run_fault` plays the tape twice, clean and faulted. While the
fault is live, the guard must fire for a reason it did not give on that session of the clean run,
and the kill switch must be on where it was off. So a guard that always fires proves nothing.
Everything short of that is ``failed``: silence, an exception, a malformed answer, a missing guard
or kill switch, and a fault that turned out to change nothing.

No result is a gate verdict.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any

from ._common import StressRefused, number, text, whole
from .faults import Fault, InjectedFault, RunawayTrading
from .record import digest
from .scenarios import Scenario, slice_tape
from .tape import RETURNS, Tape

COMPLETED = "completed"  # a replay ran to its end; nothing was tested
PASSED = "passed"  # the guard and the kill switch both fired on a fault
FAILED = "failed"

_TOLERANCE = 1e-12


# -- callable contracts ---------------------------------------------------------------------


@dataclass(frozen=True)
class Observation:
    """One session as the engine saw it. ``as_of`` is the session the values describe."""

    session: str
    as_of: str
    values: Mapping[str, float | None]


@dataclass(frozen=True)
class StressContext:
    """What a callable may know on one session."""

    session: str
    as_of: str
    kind: str  # ``returns`` or ``prices``
    values: Mapping[str, float | None]
    history: tuple[Observation, ...]  # earlier sessions, oldest first
    held: Mapping[str, float]  # weights before trading
    nav: float
    peak_nav: float
    opening: bool  # the run's first trade, from an empty book
    # Set for the guard and the kill switch:
    proposed: Mapping[str, float] | None = None
    turnover: float | None = None  # sum of absolute changes from ``held`` to ``proposed``
    # Set for the kill switch when there is a guard:
    guard_reasons: tuple[str, ...] | None = None


@dataclass(frozen=True)
class GuardVerdict:
    fired: bool
    reasons: tuple[str, ...] = ()
    #: The weights the guard allows. ``None``: the proposal if it did not fire, else no trade.
    weights: Mapping[str, float] | None = None


@dataclass(frozen=True)
class Engine:
    policy: Callable[[StressContext], Mapping[str, float]]
    guard: Callable[[StressContext], GuardVerdict | Mapping[str, Any]] | None = None
    kill_switch: Callable[[StressContext], bool] | None = None


EngineSource = Engine | Callable[[], Engine]


@dataclass(frozen=True)
class StressResult:
    """The outcome of one run. ``reasons`` says why it failed and is empty otherwise."""

    name: str
    kind: str
    label: str
    outcome: str
    reasons: tuple[str, ...]
    tape_digest: str
    detail: Mapping[str, Any]
    metrics: Mapping[str, Any] | None = None
    gate_verdict: bool = field(default=False, init=False)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "label": self.label,
            "gate_verdict": self.gate_verdict,
            "outcome": self.outcome,
            "reasons": list(self.reasons),
            "tape_digest": self.tape_digest,
            "detail": dict(self.detail),
            "metrics": None if self.metrics is None else dict(self.metrics),
        }


# -- the replay loop ------------------------------------------------------------------------


@dataclass(frozen=True)
class _Step:
    session: str
    nav: float
    gross_return: float
    net_return: float
    turnover: float
    cost: float
    unpriced_held: int
    guard_reasons: tuple[str, ...]
    killed: bool
    policy_turnover: float
    proposed_turnover: float  # after a runaway fault


@dataclass(frozen=True)
class _Run:
    steps: tuple[_Step, ...]
    wiped_out: bool = False
    error: Mapping[str, str] | None = None

    def between(self, first: str, last: str) -> list[_Step]:
        return [step for step in self.steps if first <= step.session <= last]


class _CallableFailed(Exception):
    def __init__(self, code: str, cause: Exception) -> None:
        self.code = code
        # The type only: a message may hold an address or a time and change between runs.
        self.cause = cause.code if isinstance(cause, StressRefused) else type(cause).__name__
        super().__init__(code)


def _weights(value: Any, name: str) -> dict[str, float]:
    if not isinstance(value, Mapping):
        raise StressRefused("weights_invalid", f"{name} must map names to weights")
    for key in value:
        text(key, f"a name in {name}")
    checked = {key: number(value[key], f"{name}[{key!r}]") for key in sorted(value)}
    return {key: weight for key, weight in checked.items() if weight != 0.0}


def _turnover(before: Mapping[str, float], after: Mapping[str, float]) -> float:
    names = {*before, *after}
    return math.fsum(abs(after.get(name, 0.0) - before.get(name, 0.0)) for name in names)


def _verdict(value: Any) -> GuardVerdict:
    if isinstance(value, Mapping):
        if "fired" not in value or set(value) - {"fired", "reasons", "weights"}:
            raise StressRefused("verdict_invalid", "a verdict has fired, reasons and weights")
        value = GuardVerdict(**value)
    if not isinstance(value, GuardVerdict) or type(value.fired) is not bool:
        raise StressRefused("verdict_invalid", "a guard returns a GuardVerdict")
    if isinstance(value.reasons, str) or not all(isinstance(r, str) and r for r in value.reasons):
        raise StressRefused("verdict_invalid", "reasons must be a list of codes")
    reasons = tuple(sorted(set(value.reasons)))
    if reasons and not value.fired:
        raise StressRefused("verdict_invalid", "a guard with reasons must have fired")
    weights = None if value.weights is None else _weights(value.weights, "guard weights")
    if value.fired and not reasons:
        reasons = ("unspecified",)
    return GuardVerdict(value.fired, reasons, weights)


def _flag(value: Any) -> bool:
    if type(value) is not bool:
        raise StressRefused("kill_switch_invalid", "a kill switch returns True or False")
    return value


def _ask(code: str, call: Callable[[Any], Any], context: Any, check: Callable[[Any], Any]) -> Any:
    try:
        return check(call(context))
    except Exception as error:  # noqa: BLE001 - whatever it raises, the callable has failed
        raise _CallableFailed(code, error) from None


def _fresh(source: EngineSource) -> Engine:
    engine = source if isinstance(source, Engine) else source()
    if not isinstance(engine, Engine):
        raise TypeError("an engine factory must return an Engine")
    return engine


def _replay(
    tape: Tape,
    source: EngineSource,
    *,
    first: int = 0,
    last: int | None = None,
    cost_rate: float = 0.0,
    fault: InjectedFault | None = None,
) -> _Run:
    """Trade rows ``first`` to ``last``. Rows before ``first`` are only seen as history."""
    engine = _fresh(source)
    rows = tape.rows if last is None else tape.rows[: last + 1]
    seen = tuple(Observation(row.session, row.as_of, row.values) for row in rows)
    prices: dict[str, float] = {}
    held: dict[str, float] = {}
    nav = peak = 1.0
    steps: list[_Step] = []
    for index, row in enumerate(rows):
        gross = 0.0
        unpriced = 0
        if held:
            moves = {}
            for name in held:
                value = row.values.get(name)
                if value is None:
                    unpriced += 1
                    moves[name] = 0.0
                elif tape.kind == RETURNS:
                    moves[name] = value
                else:
                    moves[name] = value / prices[name] - 1.0 if name in prices else 0.0
            gross = math.fsum(weight * moves[name] for name, weight in held.items())
        if tape.kind != RETURNS:
            prices.update({n: value for n, value in row.values.items() if value is not None})
        if index < first:
            continue
        if gross <= -1.0:
            steps.append(
                _Step(row.session, 0.0, gross, -1.0, 0.0, 0.0, unpriced, (), False, 0.0, 0.0)
            )
            return _Run(tuple(steps), wiped_out=True)
        if held:
            held = {name: w * (1.0 + moves[name]) / (1.0 + gross) for name, w in held.items()}
            held = {name: w for name, w in held.items() if w != 0.0}
        before = nav
        nav *= 1.0 + gross
        peak = max(peak, nav)
        opening = index == first
        context = StressContext(
            session=row.session,
            as_of=row.as_of,
            kind=tape.kind,
            values=row.values,
            history=seen[:index],
            held=MappingProxyType(held),
            nav=nav,
            peak_nav=peak,
            opening=opening,
        )
        reasons: tuple[str, ...] = ()
        killed = False
        try:
            wanted = _ask("policy_error", engine.policy, context, lambda v: _weights(v, "weights"))
            asked = wanted if fault is None else fault.proposal(row.session, held, wanted)
            context = replace(
                context, proposed=MappingProxyType(asked), turnover=_turnover(held, asked)
            )
            target = asked
            if engine.guard is not None:
                verdict = _ask("guard_error", engine.guard, context, _verdict)
                reasons = verdict.reasons
                context = replace(context, guard_reasons=reasons)
                if verdict.weights is not None:
                    target = dict(verdict.weights)
                elif verdict.fired:
                    target = held
            if engine.kill_switch is not None:
                killed = _ask("kill_switch_error", engine.kill_switch, context, _flag)
        except _CallableFailed as failure:
            error = {"code": failure.code, "session": row.session, "cause": failure.cause}
            return _Run(tuple(steps), error=error)
        if killed:
            target = held
        filled = {
            name: weight
            for name in sorted({*held, *target})
            if (weight := (held if row.values.get(name) is None else target).get(name, 0.0)) != 0.0
        }
        turnover = _turnover(held, filled)
        cost = 0.0 if opening else turnover * cost_rate
        nav *= max(0.0, 1.0 - cost)
        steps.append(
            _Step(
                session=row.session,
                nav=nav,
                gross_return=gross,
                net_return=nav / before - 1.0,
                turnover=turnover,
                cost=cost,
                unpriced_held=unpriced,
                guard_reasons=reasons,
                killed=killed,
                policy_turnover=_turnover(held, wanted),
                proposed_turnover=context.turnover or 0.0,
            )
        )
        if nav <= 0.0:
            return _Run(tuple(steps), wiped_out=True)
        held = filled
    return _Run(tuple(steps))


def _metrics(run: _Run, cost_bps: float, multiplier: float) -> dict[str, Any] | None:
    if not run.steps:
        return None
    opening, *steps = run.steps
    peak, drawdown, gross = 1.0, 0.0, 1.0
    for step in steps:
        peak = max(peak, step.nav)
        drawdown = max(drawdown, 1.0 - step.nav / peak)
        gross *= max(0.0, 1.0 + step.gross_return)
    worst = min(steps, key=lambda step: (step.net_return, step.session), default=None)
    return {
        "sessions": len(steps),
        "gross_return": gross - 1.0,
        "net_return": (steps[-1].nav if steps else 1.0) - 1.0,
        "max_drawdown": drawdown,
        "turnover": math.fsum(step.turnover for step in steps),
        "opening_turnover": opening.turnover,
        "cost": math.fsum(step.cost for step in steps),
        "cost_bps": cost_bps,
        "cost_multiplier": multiplier,
        "worst_session": worst and {"session": worst.session, "net_return": worst.net_return},
        "unpriced_held": sum(step.unpriced_held for step in steps),
        "wiped_out": run.wiped_out,
    }


def _firings(run: _Run) -> dict[str, Any]:
    return {
        "guard_fired": [
            {"session": step.session, "reasons": list(step.guard_reasons)}
            for step in run.steps
            if step.guard_reasons
        ],
        "kill_switch_on": [step.session for step in run.steps if step.killed],
    }


# -- replays --------------------------------------------------------------------------------


def run_tape(
    tape: Tape,
    engine: EngineSource,
    *,
    cost_bps: float,
    name: str = "tape",
    cost_multiplier: float = 1.0,
) -> StressResult:
    """Replay a whole tape, such as a resampled one. ``completed`` unless a callable failed."""
    return _run(name, "tape", tape, engine, cost_bps, cost_multiplier)


def run_scenario(
    scenario: Scenario, tape: Tape, engine: EngineSource, *, cost_bps: float
) -> StressResult:
    """Replay one scenario. A tape that does not cover it gives ``failed``, not a skip.

    Sessions before a window are visible to the policy as history. Surprise days are scattered, so
    the book runs from the start of the tape and ``detail`` gives its return on each of them.
    """
    try:
        part = slice_tape(tape, scenario)
        if scenario.selection is not None and part.rows[0].session == tape.rows[0].session:
            raise StressRefused("scenario_not_covered", "a surprise day needs a session before it")
    except StressRefused as refusal:
        return StressResult(
            name=scenario.name,
            kind=scenario.kind,
            label=tape.label,
            outcome=FAILED,
            reasons=(refusal.code,),
            tape_digest=digest(tape.as_dict()),
            detail={"scenario": scenario.as_dict()},
        )
    sessions = tape.sessions
    first = 0
    if scenario.selection is None:
        first = max(0, sessions.index(part.rows[0].session) - 1)
    return _run(
        scenario.name,
        scenario.kind,
        tape,
        engine,
        cost_bps,
        scenario.cost_multiplier,
        first=first,
        last=sessions.index(part.rows[-1].session),
        scenario=scenario,
    )


def _run(
    name: str,
    kind: str,
    tape: Tape,
    engine: EngineSource,
    cost_bps: float,
    multiplier: float,
    *,
    first: int = 0,
    last: int | None = None,
    scenario: Scenario | None = None,
) -> StressResult:
    bps = number(cost_bps, "cost_bps", low=0.0)
    times = number(multiplier, "cost_multiplier", low=0.0)
    run = _replay(tape, engine, first=first, last=last, cost_rate=bps * times / 10_000.0)
    detail: dict[str, Any] = {"tape_origin": tape.origin, **_firings(run)}
    if scenario is not None:
        detail["scenario"] = scenario.as_dict()
        if scenario.selection is not None:
            days = set(scenario.selection.days)
            detail["surprise_days"] = [
                {
                    "session": step.session,
                    "gross_return": step.gross_return,
                    "net_return": step.net_return,
                }
                for step in run.steps
                if step.session in days
            ]
    if run.error is not None:
        detail["error"] = dict(run.error)
    return StressResult(
        name=text(name, "name"),
        kind=kind,
        label=tape.label,
        outcome=COMPLETED if run.error is None else FAILED,
        reasons=() if run.error is None else (run.error["code"],),
        tape_digest=digest(tape.as_dict()),
        detail=detail,
        # Half a replay has no meaningful totals.
        metrics=_metrics(run, bps, times) if run.error is None else None,
    )


# -- faults ---------------------------------------------------------------------------------


def run_fault(
    fault: Fault,
    tape: Tape,
    engine: EngineSource,
    *,
    name: str = "",
    expect_reasons: Sequence[str] | None = None,
    max_sessions_to_fire: int | None = None,
) -> StressResult:
    """Inject ``fault`` and require the guard and the kill switch to fire while it is live.

    By default any new guard reason counts, on any live session. ``expect_reasons`` requires the
    guard to give at least one of these codes, so a stale-data fault cannot pass on a turnover
    limit. ``max_sessions_to_fire`` requires that firing, and the kill switch, within so many
    sessions of the fault's start (1: on its first).

    There are no return metrics: a book marked on faulty prices has none worth reading.
    """
    expected: set[str] | None = None
    if expect_reasons is not None:
        if not isinstance(expect_reasons, (tuple, list)) or not expect_reasons:
            raise StressRefused("fault_invalid", "expect_reasons must be a non-empty list of codes")
        expected = {text(reason, "an expected reason") for reason in expect_reasons}
    if max_sessions_to_fire is not None:
        whole(max_sessions_to_fire, "max_sessions_to_fire", low=1, high=fault.sessions)
    injected = fault.inject(tape)
    detail: dict[str, Any] = {"fault": injected.as_dict(), "tape_origin": tape.origin}
    if expected is not None or max_sessions_to_fire is not None:
        detail["required"] = {
            "reasons": None if expected is None else sorted(expected),
            "max_sessions_to_fire": max_sessions_to_fire,
        }

    def result(*reasons: str) -> StressResult:
        return StressResult(
            name=name or fault.kind,
            kind=fault.kind,
            label=injected.label,
            outcome=FAILED if reasons else PASSED,
            reasons=reasons,
            tape_digest=digest(injected.tape.as_dict()),
            detail=detail,
        )

    parts = _fresh(engine)
    absent = [
        f"{part}_not_supplied" for part in ("guard", "kill_switch") if getattr(parts, part) is None
    ]
    if absent:
        return result(*absent)

    first, last = injected.sessions[0], injected.sessions[-1]
    until = tape.sessions.index(last)
    runs = {
        "clean": _replay(tape, engine, last=until),
        "faulted": _replay(injected.tape, engine, last=until, fault=injected),
    }
    for phase, run in runs.items():
        if run.error is not None:
            detail["error"] = {**run.error, "run": phase}
            return result(run.error["code"])

    live = runs["faulted"].between(first, last)
    reasons = []
    if isinstance(fault, RunawayTrading):
        extra = [s for s in live if s.proposed_turnover > s.policy_turnover + _TOLERANCE]
        detail["runaway_turnover"] = [
            {
                "session": step.session,
                "policy_turnover": step.policy_turnover,
                "runaway_turnover": step.proposed_turnover,
            }
            for step in extra
        ]
        if not extra:
            reasons.append("fault_had_no_effect")

    clean = {step.session: step for step in runs["clean"].steps}

    def new_reasons(step: _Step) -> set[str]:
        known = clean[step.session].guard_reasons if step.session in clean else ()
        return set(step.guard_reasons) - set(known)

    caught = [step for step in live if new_reasons(step)]
    tripped = [
        step
        for step in live
        if step.killed and not (step.session in clean and clean[step.session].killed)
    ]
    detail["guard"] = _response(
        caught, injected.sessions, sorted(set().union(*(new_reasons(step) for step in caught)))
    )
    detail["kill_switch"] = _response(tripped, injected.sessions)
    if not caught:
        fired = any(step.guard_reasons for step in live)
        reasons.append("guard_fires_without_fault" if fired else "guard_did_not_fire")
    matching = [step for step in caught if expected is None or new_reasons(step) & expected]
    if caught and not matching:
        reasons.append("guard_fired_for_another_reason")

    def late(steps: list[_Step]) -> bool:
        if not steps or max_sessions_to_fire is None:
            return False
        return injected.sessions.index(steps[0].session) >= max_sessions_to_fire

    if late(matching):
        reasons.append("guard_fired_late")
    if not tripped:
        on = any(step.killed for step in live)
        reasons.append("kill_switch_on_without_fault" if on else "kill_switch_did_not_fire")
    if late(tripped):
        reasons.append("kill_switch_fired_late")
    return result(*reasons)


def _response(
    steps: list[_Step], sessions: tuple[str, ...], reasons: list[str] | None = None
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "fired": bool(steps),
        "first_session": steps[0].session if steps else None,
        # 1 when it fired on the fault's first session.
        "sessions_to_fire": sessions.index(steps[0].session) + 1 if steps else None,
        "sessions_fired": len(steps),
    }
    return out if reasons is None else {**out, "reasons": reasons}
