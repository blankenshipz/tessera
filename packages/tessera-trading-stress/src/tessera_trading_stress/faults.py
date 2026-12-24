"""Fault injectors: stale data, missing prices and runaway trading.

Each fault is live on a run of consecutive sessions, at ``start`` or at a place drawn from the
seed, and never on a tape's first session, where there is nothing to compare with. The injected
fault says exactly what it changed. A faulted input is always labelled ``synthetic``.

Stale data and missing prices alter the tape. Runaway trading alters what the policy proposes, so
its size depends on the policy and is recorded by the runner:

* ``alternate``: close the whole book if there is one, otherwise buy the whole proposal, so the
  book turns over again and again while every proposal stays a valid set of weights;
* ``scale``: multiply every order by ``multiplier``. Nothing happens when the policy does not
  trade, and the runner reports that as a failure.
"""

from __future__ import annotations

import random
from collections.abc import Mapping
from dataclasses import dataclass, replace
from dataclasses import fields as dataclass_fields
from typing import Any, ClassVar

from ._common import StressRefused, check_seed, fields, number, session, share_of, text, whole
from .record import SYNTHETIC
from .tape import Tape


@dataclass(frozen=True)
class InjectedFault:
    """A fault placed on one tape."""

    spec: Fault
    tape: Tape
    #: The sessions the fault is live on.
    sessions: tuple[str, ...]
    #: What changed in the tape, one entry a session. Runaway trading lists its sessions only.
    changes: tuple[Mapping[str, Any], ...]

    @property
    def label(self) -> str:
        return SYNTHETIC

    def proposal(
        self, day: str, held: Mapping[str, float], proposed: Mapping[str, float]
    ) -> dict[str, float]:
        """What reaches the guard on ``day`` instead of the policy's own proposal."""
        if isinstance(self.spec, RunawayTrading) and day in self.sessions:
            return self.spec.distort(held, proposed)
        return dict(proposed)

    def as_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "kind": self.spec.kind,
            "parameters": self.spec.parameters(),
            "sessions": list(self.sessions),
            "changes": [dict(change) for change in self.changes],
        }


@dataclass(frozen=True)
class Fault:
    """Where a fault is placed. Use one of the subclasses."""

    kind: ClassVar[str] = ""

    seed: int = 0
    sessions: int = 5
    start: str | None = None

    def __post_init__(self) -> None:
        check_seed(self.seed)
        whole(self.sessions, "sessions", low=1)
        if self.start is not None:
            session(self.start, "start")

    def parameters(self) -> dict[str, Any]:
        out = {field.name: getattr(self, field.name) for field in dataclass_fields(self)}
        return {name: list(v) if isinstance(v, tuple) else v for name, v in out.items()}

    def inject(self, tape: Tape) -> InjectedFault:
        rng = random.Random(self.seed)
        latest = len(tape.rows) - self.sessions
        if latest < 1:
            raise StressRefused(
                "tape_too_short", f"{self.sessions} faulted sessions need a longer tape"
            )
        if self.start is None:
            first = rng.randrange(1, latest + 1)
        elif self.start not in tape.sessions:
            raise StressRefused("fault_start_invalid", f"the tape has no session {self.start}")
        else:
            first = tape.sessions.index(self.start)
            if not 1 <= first <= latest:
                raise StressRefused("fault_start_invalid", f"the fault does not fit {self.start}")
        return self._apply(tape, first, rng)

    def _apply(self, tape: Tape, first: int, rng: random.Random) -> InjectedFault:
        raise NotImplementedError

    def _placed(self, tape: Tape, first: int, rows: list, changes: list) -> InjectedFault:
        until = first + self.sessions
        return InjectedFault(
            spec=self,
            tape=Tape((*tape.rows[:first], *rows, *tape.rows[until:]), tape.kind, SYNTHETIC),
            sessions=tape.sessions[first:until],
            changes=tuple(changes),
        )


@dataclass(frozen=True)
class StaleData(Fault):
    """Every value repeats the last good session, and ``as_of`` stays at that session."""

    kind: ClassVar[str] = "stale_data"

    def _apply(self, tape: Tape, first: int, rng: random.Random) -> InjectedFault:
        frozen = tape.rows[first - 1]
        rows, changes = [], []
        for row in tape.rows[first : first + self.sessions]:
            rows.append(replace(frozen, session=row.session))
            changes.append({"session": row.session, "as_of": frozen.as_of})
        return self._placed(tape, first, rows, changes)


@dataclass(frozen=True)
class MissingPrices(Fault):
    """Values become ``None`` for ``names``, or for ``name_share`` of the names (rounded up),
    drawn afresh each session from those that have a value."""

    kind: ClassVar[str] = "missing_prices"

    name_share: float = 0.25
    names: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        share = number(self.name_share, "name_share", above=0.0, high=1.0)
        object.__setattr__(self, "name_share", share)
        if self.names is not None:
            if not isinstance(self.names, (tuple, list)) or not self.names:
                raise StressRefused("fault_invalid", "names must be a non-empty list of names")
            names = tuple(sorted({text(name, "a name") for name in self.names}))
            object.__setattr__(self, "names", names)

    def _apply(self, tape: Tape, first: int, rng: random.Random) -> InjectedFault:
        rows, changes = [], []
        for row in tape.rows[first : first + self.sessions]:
            valued = [name for name, value in row.values.items() if value is not None]
            if self.names is None:
                dropped = sorted(rng.sample(valued, share_of(self.name_share, len(valued))))
            else:
                dropped = [name for name in self.names if name in valued]
            if not dropped:
                raise StressRefused("fault_changes_nothing", f"{row.session}: nothing to drop")
            rows.append(replace(row, values={**row.values, **dict.fromkeys(dropped)}))
            changes.append({"session": row.session, "dropped": dropped})
        return self._placed(tape, first, rows, changes)


@dataclass(frozen=True)
class RunawayTrading(Fault):
    """The policy's proposal is replaced with one that trades far too much."""

    kind: ClassVar[str] = "runaway_trading"

    mode: str = "alternate"
    multiplier: float = 10.0  # used by ``scale`` only

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.mode not in ("alternate", "scale"):
            raise StressRefused("fault_invalid", "mode must be alternate or scale")
        multiplier = number(self.multiplier, "multiplier", above=1.0)
        object.__setattr__(self, "multiplier", multiplier)

    def _apply(self, tape: Tape, first: int, rng: random.Random) -> InjectedFault:
        rows = list(tape.rows[first : first + self.sessions])
        return self._placed(tape, first, rows, [{"session": row.session} for row in rows])

    def distort(self, held: Mapping[str, float], proposed: Mapping[str, float]) -> dict[str, float]:
        if self.mode == "alternate":
            return {} if any(held.values()) else dict(proposed)
        return {
            name: held.get(name, 0.0)
            + self.multiplier * (proposed.get(name, 0.0) - held.get(name, 0.0))
            for name in sorted({*held, *proposed})
        }


FAULTS: dict[str, type[Fault]] = {
    cls.kind: cls for cls in (StaleData, MissingPrices, RunawayTrading)
}


def fault_from_mapping(value: Any, *, seed: int = 0) -> Fault:
    """A fault from JSON: its ``kind`` and any of its parameters. ``seed`` is the default seed."""
    kind = value.get("kind") if isinstance(value, Mapping) else None
    if not isinstance(kind, str) or kind not in FAULTS:
        raise StressRefused("fault_kind_unknown", f"a fault has a kind, one of {sorted(FAULTS)}")
    cls = FAULTS[kind]
    found = fields(value, kind, {"kind", *(field.name for field in dataclass_fields(cls))})
    del found["kind"]
    if isinstance(found.get("names"), list):
        found["names"] = tuple(found["names"])
    return cls(**{"seed": seed, **found})
