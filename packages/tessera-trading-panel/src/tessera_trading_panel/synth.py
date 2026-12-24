"""Seeded synthetic panels with everything planted in them written down.

Nothing here is market data: every panel, summary and source says ``synthetic``. The same spec
gives the same canonical bytes. Rows have the vendor adapter's shape and stamps (closing rows
known at the session's decision time, settled volume 28 days and settled events 90 days later
with ``.provisional`` twins at the close, ``adj_close`` at the download), so the corporate-action
audit runs on them. ``panel.truth`` lists what was planted:

* ``events``: splits (``from:to``, so ``1:2`` doubles the shares and ``2:1`` halves them), cash
  dividends, a late listing, a name entering and one leaving the universe by dollar volume, a
  halt inside a lifecycle, a lifecycle that ends, and a restated close;
* ``signal`` (rows ``signal``): correlation ``ic`` with the next label window's idiosyncratic
  return, falling by half every ``half_life`` sessions of lead, and autocorrelation ``phi``;
* ``state`` (rows ``market_state.*`` of :data:`MARKET`): shifts in the volatility of returns and
  in the signal's loading, each with type, onset, duration and magnitude. In the ``favourable``
  arm the observed state moves with them. In the ``uninformative`` arm it moves as much and as
  persistently but at unrelated times. Every other row is identical between the arms;
* ``surprise`` (rows ``risk_cue``): the log volatility of each name's next window is
  ``log_vol_sd * (sqrt(share) * cue + sqrt(1 - share) * noise)``. The cue's share is reducible;
  the rest is not, for any model.

All planted per-session quantities are indexed by the decision session *t* and act on the label
window ``open(t+1) -> open(t+2)``.
"""

from __future__ import annotations

import hashlib
import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from ._common import PanelRefused, check_day, finite, positive_int, utc_text
from .labels import FinalReturn
from .panel import Panel, SessionStamp, check_policy
from .pit import DAILY, PitRow

SYNTHETIC = "synthetic"
GENERATOR = "tessera-trading-panel-synth-v1"
CONNECTOR_ID = "trading.synthetic.panel"
MARKET = "synthetic:market"
ARMS = ("favourable", "uninformative")
VOLATILITY, LOADING = "volatility", "signal_loading"
SHIFT_TYPES = (VOLATILITY, LOADING)

MIN_NAMES, MIN_SESSIONS = 14, 80
SETTLE_VOLUME, SETTLE_EVENTS = timedelta(days=28), timedelta(days=90)
CLOSE_KNOWN = time(1, 0)  # 01:00 UTC the next day: 20:00 in New York, on standard time
RESTATED_AFTER = 15  # sessions
HALT_SESSIONS = 4
STATE_BLOCK = 5  # sessions; the uninformative arm reorders whole blocks
_QUALITY = 0.5  # correlation of the signal with the latent return driver
_MARKET_VOL, _NAME_VOL = 0.008, 0.015
_ROLES = (
    "split_1_2",
    "split_1_3",
    "split_2_1",
    "dividend_a",
    "dividend_b",
    "enters_universe",
    "leaves_universe",
    "late_listing",
    "halted",
    "delisted",
    "restated",
)


@dataclass(frozen=True)
class Shift:
    """``volatility`` multiplies all return volatility by ``1 + magnitude``; ``signal_loading``
    multiplies the signal's correlation by ``1 - magnitude`` (2 reverses it). It holds for
    ``duration`` decision sessions from index ``onset``, or to the end."""

    type: str
    onset: int
    magnitude: float
    duration: int | None = None

    def __post_init__(self) -> None:
        if self.type not in SHIFT_TYPES:
            raise PanelRefused("parameter_invalid", f"a shift type is one of {SHIFT_TYPES}")
        if isinstance(self.onset, bool) or not isinstance(self.onset, int) or self.onset < 0:
            raise PanelRefused("parameter_invalid", "a shift onset is a session index")
        limit = 2.0 if self.type == LOADING else 10.0
        if not 0 < finite(self.magnitude, "shift magnitude") <= limit:
            raise PanelRefused("parameter_invalid", f"{self.type} magnitude is in (0, {limit}]")
        if self.duration is not None:
            positive_int(self.duration, "shift duration")

    def active(self, index: int) -> bool:
        ended = self.duration is not None and index >= self.onset + self.duration
        return index >= self.onset and not ended


def default_shifts(sessions: int) -> tuple[Shift, ...]:
    """Each type twice, so that after the first onset the later one has a similar past."""
    span = max(5, sessions // 10)
    return (
        Shift(VOLATILITY, int(sessions * 0.25), 1.0, span),
        Shift(LOADING, int(sessions * 0.40), 1.5, span),
        Shift(VOLATILITY, int(sessions * 0.60), 1.0, span),
        Shift(LOADING, int(sessions * 0.80), 1.5, span),
    )


@dataclass(frozen=True)
class SynthSpec:
    seed: int
    sessions: int = 120
    names: int = 24
    arm: str = "favourable"
    ic: float = 0.05
    half_life: float = 5.0
    phi: float = 0.9
    shifts: tuple[Shift, ...] | None = None  # None: default_shifts; (): none
    reducible_share: float = 0.5
    log_vol_sd: float = 0.5
    universe_size: int | None = None  # None: two thirds of the names
    start: str = "2024-01-02"
    replay_policy: str = "provisional_all"

    def __post_init__(self) -> None:
        if isinstance(self.seed, bool) or not isinstance(self.seed, int):
            raise PanelRefused("parameter_invalid", "seed must be an integer")
        if positive_int(self.sessions, "sessions") < MIN_SESSIONS:
            raise PanelRefused("parameter_invalid", f"needs at least {MIN_SESSIONS} sessions")
        if positive_int(self.names, "names") < MIN_NAMES:
            raise PanelRefused("parameter_invalid", f"needs at least {MIN_NAMES} names")
        if self.arm not in ARMS:
            raise PanelRefused("parameter_invalid", f"arm is one of {', '.join(ARMS)}")
        check_policy(self.replay_policy)
        check_day(self.start, "start")
        if not 0 <= finite(self.ic, "ic") <= _QUALITY:
            raise PanelRefused("parameter_invalid", f"ic is in [0, {_QUALITY}]")
        if finite(self.half_life, "half_life") <= 0:
            raise PanelRefused("parameter_invalid", "half_life must be positive")
        if not 0 <= finite(self.reducible_share, "reducible_share") <= 1:
            raise PanelRefused("parameter_invalid", "reducible_share is in [0, 1]")
        if not 0 <= finite(self.log_vol_sd, "log_vol_sd") <= 1:
            raise PanelRefused("parameter_invalid", "log_vol_sd is in [0, 1]")
        if self.universe_size is not None:
            positive_int(self.universe_size, "universe_size")
        finite(self.phi, "phi")
        if not abs(self.noise_phi) < 1:
            raise PanelRefused(
                "parameter_invalid", f"phi {self.phi} cannot go with half_life {self.half_life}"
            )
        for shift in self.planted_shifts:
            if shift.onset >= self.sessions:
                raise PanelRefused("parameter_invalid", "a shift starts after the last session")

    @property
    def planted_shifts(self) -> tuple[Shift, ...]:
        return default_shifts(self.sessions) if self.shifts is None else tuple(self.shifts)

    @property
    def decay(self) -> float:
        """The return driver's autocorrelation: IC at lead k is ``ic * decay ** (k - 1)``."""
        return 0.5 ** (1.0 / self.half_life)

    @property
    def noise_phi(self) -> float:
        """The signal noise's autocorrelation that makes the whole signal's ``phi``."""
        return (self.phi - _QUALITY**2 * self.decay) / (1 - _QUALITY**2)

    @property
    def size(self) -> int:
        return self.universe_size or max(8, self.names * 2 // 3)


def _stream(spec: SynthSpec, *purpose: Any) -> random.Random:
    """An independent generator per purpose, so that changing one part (the arm, say) moves
    nothing else."""
    text = "|".join(str(part) for part in (GENERATOR, spec.seed, *purpose))
    return random.Random(int.from_bytes(hashlib.sha256(text.encode()).digest(), "big"))


def _autoregressive(rng: random.Random, phi: float, count: int) -> list[float]:
    """A stationary AR(1) with unit variance."""
    level, out = rng.gauss(0, 1), []
    for _ in range(count):
        out.append(level)
        level = phi * level + math.sqrt(1 - phi * phi) * rng.gauss(0, 1)
    return out


def _correlation(left: Sequence[float], right: Sequence[float]) -> float | None:
    if len(left) < 3:
        return None
    a, b = math.fsum(left) / len(left), math.fsum(right) / len(right)
    joint = math.fsum((x - a) * (y - b) for x, y in zip(left, right, strict=True))
    scale = math.fsum((x - a) ** 2 for x in left) * math.fsum((y - b) ** 2 for y in right)
    return round(joint / math.sqrt(scale), 6) if scale > 0 else None


def _calendar(spec: SynthSpec) -> tuple[SessionStamp, ...]:
    day = date.fromisoformat(spec.start)
    stamps: list[SessionStamp] = []
    while len(stamps) < spec.sessions:
        if day.weekday() < 5:
            known = datetime.combine(day + timedelta(days=1), CLOSE_KNOWN, UTC)
            stamps.append(SessionStamp(day.isoformat(), known))
        day += timedelta(days=1)
    return tuple(stamps)


@dataclass
class _Name:
    """One name's planted schedule and simulated bars, indexed by session."""

    entity: str
    role: str | None
    first: int
    last: int
    halted: range
    splits: dict[int, str]
    dividends: dict[int, float]
    bars: list[dict[str, float]]
    signal: list[float]
    cue: list[float]
    idiosyncratic: list[float]  # by decision session

    def trades(self, index: int) -> bool:
        return self.first <= index <= self.last and index not in self.halted


def _multiplier(split: str | None) -> float:
    if split is None:
        return 1.0
    old, new = split.split(":")
    return int(new) / int(old)


def _simulate(
    spec: SynthSpec, number: int, role: str | None, market: list[float], schedule: list[dict]
) -> _Name:
    n = spec.sessions
    entity = f"synthetic:N{number:03d}"
    setup = _stream(spec, "setup", number)
    beta = 0.6 + 0.8 * setup.random()
    price = round(30 + 170 * setup.random(), 4)
    level = 2e7 * math.exp(0.4 * setup.gauss(0, 1))
    first, last, halted = 0, n - 1, range(0)
    splits: dict[int, str] = {}
    yields: dict[int, float] = {}
    levels = [level] * n
    if role is not None and role.startswith("split_"):
        splits = {
            "split_1_2": {n // 3: "1:2"},
            "split_1_3": {n // 2: "1:3"},
            "split_2_1": {n * 2 // 3: "2:1"},
        }[role]
    elif role in ("dividend_a", "dividend_b"):
        start = n // 4 if role == "dividend_a" else n // 3
        yields = {start: 0.005, start + n // 3: 0.006}
    elif role == "enters_universe":
        levels = [1e5 if s < n * 35 // 100 else 1.5e8 for s in range(n)]
    elif role == "leaves_universe":
        levels = [1.5e8 if s < n * 55 // 100 else 1e5 for s in range(n)]
    elif role == "late_listing":
        first = n // 4
    elif role == "halted":
        halted = range(n * 45 // 100, n * 45 // 100 + HALT_SESSIONS)
    elif role == "delisted":
        last = n * 7 // 10
    if role is not None and "universe" not in role:
        levels = [6e7] * n  # inside the universe whenever it trades

    driver = _autoregressive(_stream(spec, "driver", number), spec.decay, n)
    noise = _autoregressive(_stream(spec, "signal", number), spec.noise_phi, n)
    signal = [
        _QUALITY * a + math.sqrt(1 - _QUALITY**2) * b for a, b in zip(driver, noise, strict=True)
    ]
    cues, hidden = _stream(spec, "cue", number), _stream(spec, "hidden", number)
    shocks, intraday = _stream(spec, "shock", number), _stream(spec, "intraday", number)
    cue = [cues.gauss(0, 1) for _ in range(n)]
    share, spread = spec.reducible_share, spec.log_vol_sd
    idiosyncratic = []
    for t in range(n):
        log_vol = math.sqrt(share) * cue[t] + math.sqrt(1 - share) * hidden.gauss(0, 1)
        volatility = math.exp(spread * log_vol - spread * spread)  # its mean square is 1
        loading = spec.ic / _QUALITY * schedule[t]["loading_multiplier"]
        shock = shocks.gauss(0, 1) * volatility
        scale = _NAME_VOL * schedule[t]["volatility_multiplier"]
        idiosyncratic.append(scale * (loading * driver[t] + math.sqrt(1 - loading**2) * shock))

    bars, dividends = [], {}
    early = _stream(spec, "early", number)
    for s in range(n):
        # open(s) -> open(s+1) is the label window of decision session s-1.
        own = idiosyncratic[s - 1] if s else _NAME_VOL * early.gauss(0, 1)
        gained = max(-0.6, beta * market[s] + own)
        close = round(price * math.exp(0.7 * math.log1p(gained) + 0.002 * intraday.gauss(0, 1)), 4)
        high = round(max(price, close) * (1 + 0.004 * abs(intraday.gauss(0, 1))), 4)
        low = round(min(price, close) * (1 - 0.004 * min(3.0, abs(intraday.gauss(0, 1)))), 4)
        dollars = levels[s] * math.exp(0.25 * intraday.gauss(0, 1))
        bars.append(
            {
                "open": price,
                "high": high,
                "low": low,
                "close": close,
                "volume": max(1, round(dollars / close)),
            }
        )
        cash = round(close * yields[s + 1], 4) if s + 1 in yields else 0.0
        if cash:
            dividends[s + 1] = cash
        price = round((price * (1 + gained) - cash) / _multiplier(splits.get(s + 1)), 4)
    return _Name(
        entity,
        role,
        first,
        last,
        halted,
        splits,
        dividends,
        bars,
        signal,
        cue,
        idiosyncratic,
    )


def _adjusted_closes(name: _Name, closes: Mapping[int, float]) -> dict[int, float]:
    """The vendor's back-adjusted closes as downloaded at the end: each earlier price is scaled
    by ``(prev - dividend) / prev`` and the split of every later ex-date."""
    out: dict[int, float] = {}
    factor, later = 1.0, None
    for index in sorted(closes, reverse=True):
        if later is not None:
            before = closes[index]
            factor *= (before - name.dividends.get(later, 0.0)) / before
            factor /= _multiplier(name.splits.get(later))
        out[index] = round(closes[index] * factor, 8)
        later = index
    return out


def _schedule(spec: SynthSpec, stamps: tuple[SessionStamp, ...]) -> list[dict[str, Any]]:
    out = []
    for index, stamp in enumerate(stamps):
        multipliers = {VOLATILITY: 1.0, LOADING: 1.0}
        for shift in spec.planted_shifts:
            if shift.active(index):
                sign = 1 if shift.type == VOLATILITY else -1
                multipliers[shift.type] *= 1 + sign * shift.magnitude
        if abs(spec.ic / _QUALITY * multipliers[LOADING]) > 1:
            raise PanelRefused("parameter_invalid", "overlapping loading shifts are too large")
        out.append(
            {
                "session": stamp.session,
                "volatility_multiplier": multipliers[VOLATILITY],
                "loading_multiplier": multipliers[LOADING],
            }
        )
    return out


def _observed_state(spec: SynthSpec) -> tuple[dict[str, list[float]], dict[str, float]]:
    """The market-state rows and, per type with shifts, their correlation with the regime."""
    n = spec.sessions
    regime = {
        kind: [
            math.fsum(s.magnitude for s in spec.planted_shifts if s.type == kind and s.active(t))
            for t in range(n)
        ]
        for kind in SHIFT_TYPES
    }
    shown = regime
    if spec.arm == "uninformative":
        # Reordering whole blocks keeps the state's distribution and persistence. One draw can
        # line up with the regime by luck, so the least correlated of many is used.
        rng = _stream(spec, "uninformative")
        blocks = [list(range(n))[at : at + STATE_BLOCK] for at in range(0, n, STATE_BLOCK)]
        best = math.inf
        for _ in range(200):
            rng.shuffle(blocks)
            order = [t for block in blocks for t in block]
            tried = {kind: [regime[kind][t] for t in order] for kind in SHIFT_TYPES}
            pairs = [_correlation(tried[a], regime[b]) for a in SHIFT_TYPES for b in SHIFT_TYPES]
            worst = max((abs(c) for c in pairs if c is not None), default=0.0)
            if worst < best:
                best, shown = worst, tried
    observed = {}
    for kind in SHIFT_TYPES:
        noise = _autoregressive(_stream(spec, "state", kind), 0.8, n)
        observed[kind] = [
            round(level + 0.2 * e, 6) for level, e in zip(shown[kind], noise, strict=True)
        ]
    realized = {kind: _correlation(observed[kind], regime[kind]) for kind in SHIFT_TYPES}
    return observed, {kind: value for kind, value in realized.items() if value is not None}


def _signal_truth(spec: SynthSpec, names: list[_Name], schedule: list[dict]) -> dict[str, Any]:
    """The planted numbers beside what this finite panel realised, outside loading shifts."""
    plain = [t for t, item in enumerate(schedule) if item["loading_multiplier"] == 1.0]
    volatility = [item["volatility_multiplier"] for item in schedule]
    by_lead = {}
    for lead in range(1, 6):
        pairs = [
            (name.signal[t - lead + 1], name.idiosyncratic[t] / volatility[t])
            for name in names
            for t in plain
            if t - lead + 1 >= 0 and name.trades(t - lead + 1)
        ]
        by_lead[str(lead)] = _correlation([p[0] for p in pairs], [p[1] for p in pairs])
    steps = [
        (name.signal[t], name.signal[t + 1]) for name in names for t in range(spec.sessions - 1)
    ]
    return {
        "field": "signal",
        "ic": spec.ic,
        "ic_measure": "pearson, with the next label window's idiosyncratic return",
        "half_life": spec.half_life,
        "phi": spec.phi,
        "realized_ic_by_lead": {k: v for k, v in by_lead.items() if v is not None},
        "realized_phi": _correlation([s[0] for s in steps], [s[1] for s in steps]),
    }


def _name_events(name: _Name, days: list[str]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = [
        {"kind": "split", "entity": name.entity, "session": days[index], "split": split}
        for index, split in sorted(name.splits.items())
    ]
    events += [
        {"kind": "dividend", "entity": name.entity, "session": days[index], "amount": amount}
        for index, amount in sorted(name.dividends.items())
    ]
    if name.role == "late_listing":
        events.append({"kind": "listing", "entity": name.entity, "first_session": days[name.first]})
    elif name.role == "halted":
        events.append(
            {
                "kind": "halt",
                "entity": name.entity,
                "sessions": [days[index] for index in name.halted],
            }
        )
    elif name.role == "delisted":
        events.append(
            {
                "kind": "delisting",
                "entity": name.entity,
                "last_session": days[name.last],
                "final_return": -0.3,
            }
        )
    elif name.role in ("enters_universe", "leaves_universe"):
        share = 35 if name.role == "enters_universe" else 55
        events.append(
            {
                "kind": name.role,
                "entity": name.entity,
                "volume_changes_on": days[len(days) * share // 100],
            }
        )
    return events


def synthesize(spec: SynthSpec) -> Panel:
    """The panel for ``spec``; the same spec always gives the same bytes."""
    stamps = _calendar(spec)
    days = [stamp.session for stamp in stamps]
    n = spec.sessions
    as_of = stamps[-1].decision_time + SETTLE_EVENTS + timedelta(days=10)
    schedule = _schedule(spec, stamps)
    draws = _stream(spec, "market")
    # market[s] acts on open(s) -> open(s+1), the window of decision session s-1.
    market = [
        0.0003 + _MARKET_VOL * draws.gauss(0, 1) * schedule[max(0, s - 1)]["volatility_multiplier"]
        for s in range(n)
    ]
    numbers = list(range(spec.names))
    _stream(spec, "roles").shuffle(numbers)
    roles = dict(zip(numbers, _ROLES, strict=False))
    names = [_simulate(spec, i, roles.get(i), market, schedule) for i in range(spec.names)]

    rows: list[PitRow] = []
    events: list[dict[str, Any]] = []

    def add(
        entity: str, field: str, index: int, value: Any, known: datetime, release: int = 1
    ) -> None:
        rows.append(
            PitRow(
                entity=entity,
                field=field,
                event_time=f"{days[index]}T00:00:00Z",
                known_at=utc_text(known),
                value=value,
                dimension=DAILY,
                release=release,
            )
        )

    for name in names:
        closes: dict[int, float] = {}
        for index in filter(name.trades, range(n)):
            known, bar = stamps[index].decision_time, name.bars[index]
            closes[index] = bar["close"]
            for field in ("open", "high", "low", "close"):
                add(name.entity, field, index, bar[field], known)
            planted: dict[str, Any] = {}
            if index in name.splits:
                planted["split"] = name.splits[index]
            if index in name.dividends:
                planted["dividend"] = name.dividends[index]
                planted["dividend_type"] = "CD"
            settled = [("volume", bar["volume"], SETTLE_VOLUME)]
            settled += [(field, value, SETTLE_EVENTS) for field, value in planted.items()]
            for field, value, delay in settled:
                add(name.entity, field, index, value, known + delay)
                add(name.entity, f"{field}.provisional", index, value, known)
            add(name.entity, "signal", index, round(name.signal[index], 6), known)
            add(name.entity, "risk_cue", index, round(name.cue[index], 6), known)
        events += _name_events(name, days)
        if name.role == "restated":
            index = n // 2
            bar, known = name.bars[index], stamps[index + RESTATED_AFTER].decision_time
            restated = round((bar["low"] + bar["high"]) / 2, 4)
            if restated == bar["close"]:
                restated = bar["low"]
            closes[index] = restated
            add(name.entity, "close", index, restated, known, release=2)
            events.append(
                {
                    "kind": "restatement",
                    "entity": name.entity,
                    "field": "close",
                    "session": days[index],
                    "original": bar["close"],
                    "original_known_at": utc_text(stamps[index].decision_time),
                    "restated": restated,
                    "restated_known_at": utc_text(known),
                }
            )
        if name.role == "delisted":
            known = stamps[name.last + 1].decision_time
            add(name.entity, "lifecycle.delisted_at", name.first, days[name.last], known)
        for index, value in _adjusted_closes(name, closes).items():
            add(name.entity, "adj_close", index, value, as_of)

    observed, correlations = _observed_state(spec)
    for kind, values in observed.items():
        for index, value in enumerate(values):
            add(MARKET, f"market_state.{kind}", index, value, stamps[index].decision_time)

    shifts = []
    for shift in spec.planted_shifts:
        item: dict[str, Any] = {
            "type": shift.type,
            "onset_index": shift.onset,
            "onset_session": days[shift.onset],
            "magnitude": shift.magnitude,
        }
        if shift.duration is not None:
            item["duration"] = shift.duration
        shifts.append(item)
    truth = {
        "label": SYNTHETIC,
        "generator": GENERATOR,
        "seed": spec.seed,
        "events": sorted(events, key=lambda e: (e["kind"], e["entity"], e.get("session", ""))),
        "signal": _signal_truth(spec, names, schedule),
        "state": {
            "arm": spec.arm,
            "entity": MARKET,
            "fields": {kind: f"market_state.{kind}" for kind in SHIFT_TYPES},
            "shifts": shifts,
            "schedule": schedule,
            "realized_state_regime_correlation": correlations,
        },
        "surprise": {
            "cue_field": "risk_cue",
            "log_vol_sd": spec.log_vol_sd,
            "reducible_share": spec.reducible_share,
            "irreducible_share": 1 - spec.reducible_share,
        },
    }
    return Panel(
        stamps=stamps,
        rows=tuple(rows),
        as_of=as_of,
        replay_policy=spec.replay_policy,
        sources=(
            {
                "connector_id": CONNECTOR_ID,
                "known_at_basis": "source",
                "licence_label": SYNTHETIC,
            },
        ),
        label=SYNTHETIC,
        universe_size=spec.size,
        truth=truth,
    )


def planted_final_returns(panel: Panel) -> tuple[FinalReturn, ...]:
    """The planted delistings as ``build_labels`` input."""
    if panel.label != SYNTHETIC or panel.truth is None:
        raise PanelRefused("not_synthetic", "only a synthetic panel carries planted truth")
    return tuple(
        FinalReturn(event["entity"], event["last_session"], event["final_return"], SYNTHETIC)
        for event in panel.truth["events"]
        if event["kind"] == "delisting"
    )


def summary(panel: Panel) -> dict[str, Any]:
    """What ``tessera trading panel synth`` prints: identity and planted events, no rows."""
    if panel.label != SYNTHETIC or panel.truth is None:
        raise PanelRefused("not_synthetic", "only a synthetic panel carries planted truth")
    state = panel.truth["state"]
    return {
        "label": SYNTHETIC,
        "generator": panel.truth["generator"],
        "seed": panel.truth["seed"],
        "arm": state["arm"],
        "sessions": len(panel.stamps),
        "first_session": panel.sessions[0],
        "last_session": panel.sessions[-1],
        "names": len({row.entity for row in panel.rows if row.field == "close"}),
        "rows": len(panel.rows),
        "universe_size": panel.universe_size,
        "replay_policy": panel.replay_policy,
        "sources": [dict(source) for source in panel.sources],
        "events": panel.truth["events"],
        "signal": panel.truth["signal"],
        "shifts": state["shifts"],
        "surprise": panel.truth["surprise"],
        "sha256": panel.digest,
    }
