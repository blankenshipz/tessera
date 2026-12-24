"""One whole paper day (``tessera_trading_strategy.daily``) on synthetic data.

Every price, gate record and season here is made up, the ledger's clock is set by the test, and
sockets are blocked.
"""

from __future__ import annotations

import contextlib
import json
import math
import socket
import sys
import threading
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from pathlib import Path

import pytest
from trading_package import trading  # noqa: F401  (puts tessera_trading on the path)

_PACKAGES = Path(__file__).resolve().parents[1] / "packages"
for _source in sorted(_PACKAGES.glob("tessera-trading*/src")):
    if str(_source) not in sys.path:
        sys.path.insert(0, str(_source))

import tessera_trading_strategy as strategy  # noqa: E402
from tessera_trading_book import GuardLimits, WindDownSchedule  # noqa: E402
from tessera_trading_execution import ExecutionMode  # noqa: E402
from tessera_trading_strategy import StrategyError, cli, daily, runner  # noqa: E402
from tessera_trading_strategy.daily import (  # noqa: E402
    PAPER_DAY_STAGES,
    PaperDayRequest,
    PaperDayStatus,
    run_paper_day,
)
from tessera_trading_tournament import capital_boundary  # noqa: E402
from tessera_trading_tournament import cli as tournament_cli  # noqa: E402
from tessera_trading_tournament.commitments import ForecastFormat, commit_forecast  # noqa: E402
from tessera_trading_tournament.freeze import register_contestant  # noqa: E402
from tessera_trading_tournament.season_ledger import SeasonLedger  # noqa: E402
from test_trading_capital_boundary import VERSION, Records  # noqa: E402
from test_trading_strategy_runner_synthetic import _export  # noqa: E402
from test_trading_tournament_commitments import Clock, card  # noqa: E402

# A Friday that can decide, and the two sessions after it. Each cutoff is before the fill's open.
FIRST, SECOND, THIRD = SESSIONS = ("2011-01-21", "2011-01-24", "2011-01-25")
CUTOFFS = ("2011-01-24T14:00:00+00:00", "2011-01-25T14:00:00+00:00", "2011-01-26T14:00:00+00:00")
MODEL = {name: getattr(VERSION, name) for name in VERSION.__dataclass_fields__}
CASH = 10_000.0
NAMES = tuple(f"synthetic:N{index:03d}" for index in range(24))


@pytest.fixture(scope="module")
def inputs(tmp_path_factory):
    return _export(tmp_path_factory.mktemp("day"), arm="favourable", ic=0.4, sessions=290)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*_arguments, **_keywords):
        raise AssertionError("a paper day opened a connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)


class Desk:
    """A started season with one contestant, and the operator's file."""

    def __init__(self, root: Path, inputs: Path, forecast_format=None, universe=NAMES) -> None:
        self.root, self.inputs, self.clock, self.records = root, inputs, Clock(), Records()
        self.clock.now = datetime.fromisoformat("2011-01-20T00:00:00+00:00")
        days = [
            {"trading_date": day, "cutoff": cutoff}
            for day, cutoff in zip(SESSIONS, CUTOFFS, strict=True)
        ]
        self.ledger = SeasonLedger.create(
            root / "data",
            "s1",
            gate_card=card(),
            universe=universe,
            schedule=days,
            forecast_format=forecast_format,
            clock=self.clock,
        )
        self.ledger.start(card())
        self.contestant = register_contestant(self.ledger, "A", {"model": "a"})["contestant_id"]
        self.operator = root / "operator.json"
        self.operator.write_text(
            json.dumps({"capital_cap": 50_000, "kill_switch_file": str(root / "KILL")})
        )
        self.before = self.state()

    def request(self, session=FIRST, **changes) -> PaperDayRequest:
        request = PaperDayRequest(
            session=session,
            contestant_id=self.contestant,
            inputs_dir=self.inputs,
            spec=self.inputs / runner.SPEC_FILE,
            guard_limits=GuardLimits(),
            starting_cash=CASH,
            notional=20_000.0,
            model_version=MODEL,
            operator_config=self.operator,
        )
        return replace(request, **changes)

    def run(self, session=FIRST, **changes):
        now = datetime.fromisoformat(CUTOFFS[SESSIONS.index(session)]).replace(hour=13)
        self.clock.now = max(self.clock.now, now)
        request = self.request(session, **changes)
        return run_paper_day(request, ledger=self.ledger, records=self.records)

    def state(self) -> tuple:
        """Every file under the data root but SQLite's own, and the ledger's head."""
        files = {
            str(path.relative_to(self.root)): path.read_bytes()
            for path in sorted((self.root / "data").rglob("*"))
            if path.is_file() and not path.name.startswith("ledger.sqlite")
        }
        folders = [path.name for path in (self.root / "data").rglob("*") if path.is_dir()]
        return files, sorted(folders), self.ledger.head()

    def entries(self) -> list:
        return self.ledger.rows("commitments")

    def folder(self) -> Path:
        return self.root / "data/tournament/s1/paper-days" / self.contestant

    def names(self) -> list[str]:
        folder = self.folder()
        return sorted(path.name for path in folder.iterdir()) if folder.is_dir() else []

    def crash(self, monkeypatch, stage, session=FIRST, **changes) -> None:
        """Stop a run in a stage after its commit. The rehearsal, which comes before, passes."""
        real = getattr(daily._Day, stage)

        def fail(day):
            if not self.ledger.rows("commitments", trading_date=session):
                return real(day)
            raise OSError("made up")

        with monkeypatch.context() as patch:
            patch.setattr(daily._Day, stage, fail)
            with pytest.raises(OSError, match="made up"):
                self.run(session, **changes)

    def refused(self, code, *arguments, **changes) -> str:
        with pytest.raises(StrategyError) as caught:
            self.run(*arguments, **changes)
        assert caught.value.code == code
        return caught.value.detail


@pytest.fixture(scope="module")
def shared():
    """Answers of the two slow, pure steps on the one unchanging cut, computed once each."""
    return {}


@pytest.fixture(autouse=True)
def _compute_once(monkeypatch, shared):
    read, build = daily.read_inputs, daily.build_feature_table

    def read_once(spec, inputs_dir):
        key = (spec, str(inputs_dir))
        if key not in shared:
            shared[key] = read(spec, inputs_dir)
        return shared[key]

    def build_once(panel, sessions, *, final_returns):
        key = (panel.digest, tuple(sessions), tuple(final_returns))
        if key not in shared:
            shared[key] = build(panel, sessions, final_returns=final_returns)
        return shared[key]

    monkeypatch.setattr(daily, "read_inputs", read_once)
    monkeypatch.setattr(daily, "build_feature_table", build_once)


@pytest.fixture
def desk(tmp_path, inputs):
    made = Desk(tmp_path, inputs)
    with contextlib.closing(made.ledger):
        yield made


def _outputs(result) -> dict:
    return {stage["stage"]: stage["output"] for stage in result.record["stages"]}


def _weights(outputs) -> dict[str, float]:
    """What the fill really holds, from its positions and prices."""
    after = outputs["paper_fill"]["book_after"]
    values = {name: size * after["marks"][name] for name, size in after["positions"].items()}
    return {name: value / (sum(values.values()) + after["cash"]) for name, value in values.items()}


# -- a day ---------------------------------------------------------------------------------------


def test_a_day_runs_every_stage_in_order_and_records_it(desk, monkeypatch):
    called, rehearsed = [], []
    folder = f"data/tournament/s1/paper-days/{desk.contestant}/"
    lock, pending = folder + ".lock", f"{folder}{FIRST}.pending.json"
    for name in PAPER_DAY_STAGES:
        real = getattr(daily._Day, name)

        def stage(self, name=name, real=real):
            # Nothing but the lock before the commit, and no day file before the last stage ends.
            early = desk.entries() == []
            assert list(desk.state()[0]) == ([lock] if early else [lock, pending])
            if early and name not in ("freeze", "forecast", "commit"):
                rehearsed.append(name)
            else:
                assert early == (name in ("freeze", "forecast", "commit"))
                called.append(name)
            return real(self)

        monkeypatch.setattr(daily._Day, name, stage)
    done = desk.run()

    order = ["freeze", "forecast", "commit", "plan", "guard", "paper_fill", "reconcile"]
    assert called == order == [stage["stage"] for stage in done.record["stages"]]
    assert rehearsed == order[3:]
    assert done.record["data_timing"] == "recorded"
    assert list(desk.state()[0]) == [f"{folder}{FIRST}.json"]
    assert done.status is PaperDayStatus.COMPLETED
    record, out = done.record, _outputs(done)
    assert (record["session"], record["fill_session"], record["mode"]) == (FIRST, SECOND, "paper")
    assert record["evidence_class"] == "live_paper_descriptive" and record["synthetic"] is True

    (entry,) = desk.entries()
    kept = desk.ledger.content("commitments", entry["seq"])
    assert entry["status"] == "committed"
    assert out["commit"]["sha256"] == entry["sha256"] == sha256(kept).hexdigest()
    committed = {row["name"]: row["forecast"] for row in map(json.loads, kept.splitlines())}
    assert committed == out["forecast"]["scores"]
    assert all(json.loads(line)["synthetic"] is True for line in kept.splitlines())

    assert out["guard"]["trimmed"] is False
    assert _weights(out) == pytest.approx(out["plan"]["target_weights"])
    orders = out["paper_fill"]["execution"]["orders"]
    assert orders and {order["source"] for order in orders} == {"paper_simulated"}
    assert out["reconcile"]["weights"]["reconciled"] is True
    assert out["reconcile"]["orders"] == len(orders)
    assert desk.ledger.verify_chain()["verified"] is True


def test_the_record_is_canonical_has_no_clock_and_is_the_same_in_another_season(desk, tmp_path):
    first = desk.run().content
    record = json.loads(first)
    canonical = json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
    assert first == canonical.encode("ascii")
    other = Desk(tmp_path / "other", desk.inputs)
    with contextlib.closing(other.ledger):
        other.clock.now = datetime.fromisoformat("2011-01-23T05:06:07+00:00")
        assert other.request().session == FIRST
        result = run_paper_day(other.request(), ledger=other.ledger, records=other.records)
        assert result.content == first


def test_the_next_day_starts_from_the_book_the_day_before_left(desk):
    first, second = desk.run(), desk.run(SECOND)
    before, after = first.record, second.record
    assert after["previous_record"] == before["record_digest"]
    fill = _outputs(second)["paper_fill"]
    assert fill["book_before"] == before["book_after"]
    # What the planner thinks is held is what the paper book holds at the new open.
    marks = fill["book_after"]["marks"] | {
        order["name"]: order["fill_price"] for order in fill["execution"]["orders"]
    }
    held = {n: size * marks[n] for n, size in before["book_after"]["positions"].items()}
    nav = math.fsum(held.values()) + before["book_after"]["cash"]
    assert fill["execution"]["nav_before"] == pytest.approx(nav)
    expected = {name: value / nav for name, value in held.items()}
    assert _outputs(second)["plan"]["previous_weights"] == pytest.approx(expected)
    # The guard's value moves with the book, before costs.
    moved = after["guard_state"]["nav"] / before["guard_state"]["nav"]
    held_before = _outputs(first)["paper_fill"]["execution"]["reconciliation"]["nav"]
    assert moved == pytest.approx(nav / held_before)

    # The first day still answers as it did, and a day in between cannot be added later.
    assert desk.run().content == first.content
    assert len(desk.entries()) == 2


def test_the_forecast_is_the_backtests_file_for_the_session(desk, tmp_path):
    runner.run_strategy(desk.inputs / runner.SPEC_FILE, desk.inputs, tmp_path / "run")
    files = runner.split_forecasts((tmp_path / "run" / runner.FORECASTS_FILE).read_bytes())
    for session in SESSIONS:
        made = _outputs(desk.run(session))["forecast"]
        assert made["sha256"] == sha256(files[made["file"]]).hexdigest()


# -- runs again ----------------------------------------------------------------------------------


def test_a_second_run_returns_the_same_bytes_and_writes_nothing(desk, monkeypatch):
    first = desk.run()
    state = desk.state()
    # Not even the cutoff, a kill switch or a lost gate changes what was done.
    desk.clock.to("2011-02-01", 0)
    (desk.root / "KILL").touch()
    desk.records.scores.clear()
    monkeypatch.setattr(daily, "_Day", None)
    again = desk.run()
    assert again.status is PaperDayStatus.ALREADY_RECORDED
    assert again.content == first.content and again.record == first.record
    assert desk.state() == state
    files, _folders, _head = state
    assert list(files) == [f"data/tournament/s1/paper-days/{desk.contestant}/{FIRST}.json"]
    assert len(desk.entries()) == 1


def test_a_recorded_day_with_other_inputs_is_refused(desk, tmp_path):
    desk.run()
    state = desk.state()
    spec = json.loads((desk.inputs / runner.SPEC_FILE).read_text())
    for changes in (
        {"notional": 21_000.0},
        {"starting_cash": CASH + 1},
        {"guard_limits": GuardLimits(max_gross=0.5)},
        {"spec": spec | {"band_bps": 20}},
        {"model_version": MODEL | {"score_id": "other"}},
    ):
        desk.refused("day_inputs_changed", **changes)
    # Changed settings do not carry on the same book the next day either.
    desk.refused("settings_changed", SECOND, guard_limits=GuardLimits(max_gross=0.5))
    assert desk.state() == state


def test_a_changed_record_is_refused(desk):
    desk.run()
    (path,) = desk.root.glob("data/tournament/s1/paper-days/*/*.json")
    path.write_bytes(path.read_bytes().replace(b'"mode":"paper"', b'"mode":"other"'))
    desk.refused("day_record_damaged")
    desk.refused("day_record_damaged", SECOND)


@pytest.mark.parametrize("field", ["season_id", "contestant_id"])
@pytest.mark.parametrize("kind", ["day", "pending", "abandoned"])
def test_a_file_of_another_season_or_contestant_is_refused(desk, monkeypatch, kind, field):
    """The file is sound and has the right name; only whose it is differs."""
    if kind == "day":
        desk.run()
    else:
        desk.crash(monkeypatch, "plan")
    if kind == "abandoned":
        _abandon(desk)
    (path,) = desk.folder().glob("*.json")
    record = json.loads(path.read_bytes())
    del record["record_digest"]
    path.write_bytes(daily._sealed({**record, field: "other"}))
    state = desk.state()
    assert field in desk.refused("day_record_damaged")
    if kind == "pending":  # the inputs of someone else's day are not put on record as this one's
        assert _abandon(desk).record["inputs"] is None
        return
    assert field in desk.refused("day_record_damaged", SECOND)
    if kind == "abandoned":
        with pytest.raises(StrategyError, match="^day_record_damaged: "):
            _abandon(desk)
    assert desk.state() == state


def test_an_earlier_day_cannot_be_added_after_a_later_one(desk):
    desk.run(SECOND)
    state = desk.state()
    desk.refused("day_out_of_order", FIRST)
    assert desk.state() == state


# -- the cutoff ----------------------------------------------------------------------------------


def test_a_missed_cutoff_is_a_status_and_leaves_nothing(desk):
    desk.clock.to(SECOND, 14)
    done = desk.run()
    assert done.status is PaperDayStatus.MISSED_CUTOFF == "missed_cutoff"
    assert done.content is None and done.record is None
    assert "2011-01-24T14:00:00" in done.reason
    assert desk.entries() == [] and desk.state() == desk.before


def test_a_cutoff_that_passes_during_the_forecast_leaves_nothing_either(desk, monkeypatch):
    real = daily._Day.forecast

    def slow(self):
        done = real(self)
        desk.clock.to(SECOND, 14)
        return done

    monkeypatch.setattr(daily._Day, "forecast", slow)
    assert desk.run().status is PaperDayStatus.MISSED_CUTOFF
    assert desk.entries() == [] and desk.state() == desk.before


def test_a_late_file_is_still_recorded_as_missed_unless_asked_not_to(desk):
    desk.clock.to(SECOND, 14)
    row = commit_forecast(
        desk.ledger, desk.contestant, FIRST, b"late", universe=desk.ledger.universe
    )
    assert row["status"] == "missed_cutoff"
    done = desk.run()
    assert (done.status, len(desk.entries())) == (PaperDayStatus.MISSED_CUTOFF, 1)


# -- the guard -----------------------------------------------------------------------------------


def test_a_breach_trims_the_plan_and_the_trimmed_plan_is_filled(desk):
    out = _outputs(desk.run(guard_limits=GuardLimits(max_position_weight=0.1, max_gross=0.6)))
    planned, guarded = out["plan"]["target_weights"], out["guard"]["weights"]
    assert max(planned.values()) > 0.1 and sum(planned.values()) == pytest.approx(1.0)
    assert out["guard"]["trimmed"] is True
    reasons = [item["reason"] for item in out["guard"]["interventions"]]
    assert reasons == ["max_position_weight", "max_gross"]
    assert max(guarded.values()) <= 0.1 and sum(guarded.values()) == pytest.approx(0.6)

    assert _weights(out) == pytest.approx(guarded)
    execution = out["paper_fill"]["execution"]
    assert execution["plan_id"] == out["guard"]["guarded_plan"]["plan_id"]
    assert execution["plan_id"] != out["plan"]["plan_id"]
    rows = out["reconcile"]["weights"]["names"]
    assert {row["name"]: row["planned_weight"] for row in rows} == guarded


def _halve(monkeypatch, start) -> None:
    """Every open from ``start`` on is half of what it was."""
    real = daily.build_open_tape

    def halved(panel):
        tape = real(panel)
        opens = {
            name: {day: price / 2 if day >= start else price for day, price in values.items()}
            for name, values in tape.opens.items()
        }
        return replace(tape, opens=opens)

    monkeypatch.setattr(daily, "build_open_tape", halved)


def _idle(desk, session, **changes) -> dict:
    """Run a day that starts and ends in cash, and give its stages."""
    entries, rehearsed, real = len(desk.entries()), [], daily._Day.reconcile

    def reconcile(self):
        rehearsed.append(len(desk.entries()) == entries)
        return real(self)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(daily._Day, "reconcile", reconcile)
        done = desk.run(session, **changes)
    assert rehearsed == [True, False]
    out = _outputs(done)
    fill = out["paper_fill"]
    before, after = fill["book_before"], fill["book_after"]
    assert before["positions"] == after["positions"] == after["marks"] == {}
    assert before["cash"] == after["cash"] > 0
    assert fill["execution"]["orders"] == [] and fill["execution"]["cost"] == 0
    assert fill["execution"]["session"] == after["session"] == done.record["fill_session"]
    assert out["reconcile"]["orders"] == 0
    assert out["reconcile"]["weights"]["reconciled"] is True
    assert done.record["planner_state"]["holdings"] == []
    assert len(desk.entries()) == entries + 1
    assert desk.run(session, **changes).content == done.content
    assert len(desk.entries()) == entries + 1
    return out


def _all_cut(out) -> None:
    """The plan had names, and the guard left each of them at 0."""
    planned, guard = out["plan"]["target_weights"], out["guard"]
    assert planned and guard["trimmed"] is True and guard["weights"] == {}
    assert guard["guarded_plan"]["target_weights"] == dict.fromkeys(planned, 0.0)
    assert guard["guarded_plan"]["plan_id"] != out["plan"]["plan_id"]
    rows = out["reconcile"]["weights"]["names"]
    assert {row["name"]: row["planned_weight"] for row in rows} == dict.fromkeys(planned, 0.0)


def test_days_go_on_after_a_finished_wind_down(desk, monkeypatch):
    _halve(monkeypatch, THIRD)
    limits = GuardLimits(
        max_drawdown=0.2, fallback_mode="wind_down", wind_down=WindDownSchedule((0.0,))
    )
    assert desk.run(guard_limits=limits).record["book_after"]["positions"]
    second = desk.run(SECOND, guard_limits=limits)
    assert second.record["book_after"]["positions"] == {}
    assert _outputs(second)["reconcile"]["orders"] > 0
    _all_cut(_idle(desk, THIRD, guard_limits=limits))


def test_days_go_on_when_hold_has_let_the_book_run_empty(desk, monkeypatch):
    _halve(monkeypatch, THIRD)
    limits = GuardLimits(max_drawdown=0.2)
    held = desk.run(guard_limits=limits).record["book_after"]["positions"]
    assert held
    real = daily.walk_forward

    def without_held(*arguments, **keywords):
        (found,) = real(*arguments, **keywords)
        scores = {name: s for name, s in found.scores.items() if name not in held}
        return (replace(found, scores=scores),)

    with monkeypatch.context() as patch:  # so that every held name is sold, and no buy is allowed
        patch.setattr(daily, "walk_forward", without_held)
        second = desk.run(SECOND, guard_limits=limits)
    assert second.record["book_after"]["positions"] == {}
    out = _idle(desk, THIRD, guard_limits=limits)
    _all_cut(out)
    assert [item["reason"] for item in out["guard"]["interventions"]] == ["max_drawdown"]


def test_a_first_day_that_may_hold_nothing_is_recorded(desk):
    _all_cut(_idle(desk, FIRST, guard_limits=GuardLimits(max_gross=0.0)))


def test_a_day_with_an_empty_plan_and_an_empty_book_is_recorded(desk, monkeypatch):
    """No forecast name opens at the fill, so the planner itself has nothing to buy."""
    real = daily.build_open_tape

    def closed(panel):
        tape = real(panel)
        opens = {
            name: {day: price for day, price in values.items() if day != SECOND}
            for name, values in tape.opens.items()
        }
        return replace(tape, opens=opens)

    monkeypatch.setattr(daily, "build_open_tape", closed)
    out = _idle(desk, FIRST)
    assert out["plan"]["target_weights"] == out["guard"]["guarded_plan"]["target_weights"] == {}
    assert out["guard"]["trimmed"] is False
    assert out["paper_fill"]["execution"]["plan_id"] == out["plan"]["plan_id"]


# -- paper only ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "code"),
    [
        ("live", "live_mode_not_available"),
        (ExecutionMode.LIVE, "live_mode_not_available"),
        ("shadow_live", "paper_mode_required"),
        (ExecutionMode.SHADOW_LIVE, "paper_mode_required"),
        ("broker", "execution_mode_unknown"),
        (None, "execution_mode_unknown"),
        (object(), "execution_mode_unknown"),
    ],
)
def test_any_other_mode_is_refused_before_anything_is_read(desk, mode, code):
    desk.refused(code, mode=mode, inputs_dir="/nowhere")
    assert desk.state() == desk.before and desk.records.reads == []


def test_without_the_execution_package_another_mode_is_still_refused(monkeypatch):
    monkeypatch.setitem(sys.modules, "tessera_trading_execution", None)
    daily.require_paper_mode("paper")
    for mode in ("live", "shadow_live", "broker"):
        with pytest.raises(StrategyError, match="^paper_mode_required: "):
            daily.require_paper_mode(mode)


# -- failures ------------------------------------------------------------------------------------


@pytest.mark.parametrize("stage", ["freeze", "forecast", "commit"])
def test_a_failure_up_to_the_commit_leaves_nothing(desk, monkeypatch, stage):
    def fail(self):
        raise StrategyError("made_up_failure", stage)

    with monkeypatch.context() as patch:
        if stage == "commit":  # inside the ledger's own transaction
            patch.setattr(daily._Day, "_entry", lambda self: b"not a forecast file")
            desk.refused("forecast_invalid")
        else:
            patch.setattr(daily._Day, stage, fail)
            desk.refused("made_up_failure")
    assert desk.entries() == [] and desk.state() == desk.before


def test_a_day_that_may_not_trade_leaves_no_entry(desk):
    (desk.root / "KILL").touch()
    desk.refused("kill_switch_engaged")
    (desk.root / "KILL").unlink()
    desk.refused("capital_cap_exceeded", notional=50_001.0)
    desk.refused("contestant_not_found", contestant_id="b" * 64)
    desk.records.set_claim(verdict="fail")
    desk.refused("research_gate_not_passed")
    assert desk.state() == desk.before


@pytest.mark.parametrize("stage", ["plan", "guard", "paper_fill", "reconcile"])
def test_a_failure_after_the_commit_is_finished_by_the_next_run(desk, monkeypatch, stage):
    desk.crash(monkeypatch, stage)
    head = desk.state()[2]
    assert desk.names() == [f"{FIRST}.pending.json"] and len(desk.entries()) == 1
    # The entry was in time, so the day can be finished after the cutoff, with that forecast.
    desk.clock.to("2011-02-01", 0)
    done = desk.run()
    assert done.status is PaperDayStatus.COMPLETED
    assert _outputs(done)["commit"]["sha256"] == desk.entries()[0]["sha256"]
    assert desk.state()[2] == head and desk.names() == [f"{FIRST}.json"]


@pytest.mark.parametrize("late", [False, True])
def test_a_committed_day_cannot_be_finished_with_other_inputs(desk, monkeypatch, late):
    desk.crash(monkeypatch, "plan")
    if late:
        desk.clock.to("2011-02-01", 0)
    state = desk.state()
    spec = json.loads((desk.inputs / runner.SPEC_FILE).read_text())
    for changes in (
        {"guard_limits": GuardLimits(max_gross=0.5)},
        {"starting_cash": CASH + 1},
        {"notional": 21_000.0},
        {"spec": spec | {"band_bps": 20}},
        {"model_version": MODEL | {"score_id": "other"}},
    ):
        assert "already committed with other" in desk.refused("day_inputs_changed", **changes)
    assert desk.state() == state
    assert desk.run().status is PaperDayStatus.COMPLETED


def test_an_entry_without_its_inputs_is_not_finished_after_the_cutoff(desk, monkeypatch):
    desk.crash(monkeypatch, "plan")
    pending = desk.folder() / f"{FIRST}.pending.json"
    kept = pending.read_bytes()
    pending.write_bytes(kept.replace(b"20000.0", b"30000.0"))
    desk.refused("day_record_damaged")
    pending.unlink()
    desk.clock.to("2011-02-01", 0)
    desk.refused("day_inputs_changed")
    assert desk.names() == []


def test_a_crash_between_the_marker_and_the_entry_binds_nothing(desk, monkeypatch):
    class Killed(BaseException):
        pass

    def killed(self, content):
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(daily._Day, "_add_entry", killed)
        with pytest.raises(Killed):
            desk.run()
    assert desk.names() == [f"{FIRST}.pending.json"] and desk.entries() == []
    assert desk.run(notional=21_000.0).record["inputs"]["notional"] == 21_000.0
    assert desk.names() == [f"{FIRST}.json"]


def test_a_stale_marker_is_removed_with_a_missed_cutoff(desk):
    marker = desk.folder() / f"{FIRST}.pending.json"
    marker.parent.mkdir(parents=True)
    marker.write_text("{}")
    desk.clock.to(SECOND, 14)
    assert desk.run().status is PaperDayStatus.MISSED_CUTOFF
    assert desk.state() == desk.before


def test_every_new_name_is_made_durable_in_its_folder(desk, monkeypatch):
    synced, real = [], daily._sync

    def sync(folder):
        synced.append((folder.name, sorted(path.name for path in folder.iterdir())))
        real(folder)

    monkeypatch.setattr(daily, "_sync", sync)
    desk.run()
    own, pending, day = desk.contestant, f"{FIRST}.pending.json", f"{FIRST}.json"
    assert synced[0][0] == "s1" and "paper-days" in synced[0][1]
    assert synced[1] == ("paper-days", [own])
    assert [names for folder, names in synced[2:] if folder == own] == [
        [".lock", pending],
        [".lock", day, pending],
        [".lock", day],
    ]


def test_scratch_files_of_a_crash_are_removed_by_the_next_run(desk, monkeypatch):
    class Killed(BaseException):
        pass

    def killed(*_arguments):
        raise Killed

    real = daily.os.unlink

    def unlink(path, **keywords):
        if ".day-" not in str(path):
            real(path, **keywords)

    with monkeypatch.context() as patch:  # a killed process does not clean up either
        patch.setattr(daily.os, "replace", killed)
        patch.setattr(daily.os, "unlink", unlink)
        with pytest.raises(Killed):
            desk.run()
    (left,) = desk.names()
    assert left.startswith(".day-")
    # Even a run that records nothing removes it, and then the folders.
    desk.refused("notional_understated", notional=CASH / 2)
    assert desk.state() == desk.before


# -- the season's universe -----------------------------------------------------------------------


@pytest.mark.parametrize("pinned", [("synthetic:X1", "synthetic:X2"), NAMES[1:]])
def test_a_forecast_of_names_the_season_did_not_pin_is_refused(tmp_path, inputs, pinned):
    desk = Desk(tmp_path, inputs, universe=pinned)
    with contextlib.closing(desk.ledger):
        assert "synthetic:N000" in desk.refused("universe_mismatch")
        assert desk.entries() == [] and desk.state() == desk.before


def test_a_pinned_name_without_a_forecast_lowers_the_coverage(tmp_path, inputs):
    desk = Desk(tmp_path, inputs, universe=(*NAMES, "synthetic:X1"))
    with contextlib.closing(desk.ledger):
        out = _outputs(desk.run())
        covered = len(out["forecast"]["scores"])
        assert 0 < covered < len(NAMES)  # the strategy takes only some of the names of its cut
        entry = out["commit"]
        assert (entry["covered_count"], entry["universe_count"]) == (covered, len(NAMES) + 1)


# -- what the fill would refuse ------------------------------------------------------------------


def test_a_book_that_outgrew_the_notional_is_refused_before_the_commit(desk):
    first = desk.run(notional=CASH)
    assert first.status is PaperDayStatus.COMPLETED
    state = desk.state()
    detail = desk.refused("notional_understated", SECOND, notional=CASH)
    assert "the book may hold" in detail
    assert desk.state() == state and len(desk.entries()) == 1
    # Nothing was committed, so the same day runs with room to grow, and so does the next.
    second = desk.run(SECOND, notional=2 * CASH)
    assert second.record["previous_record"] == first.record["record_digest"]
    assert desk.run(THIRD, notional=2 * CASH).status is PaperDayStatus.COMPLETED


def test_a_book_over_the_operators_cap_is_refused_before_the_commit(desk):
    desk.run()
    state = desk.state()
    config = json.loads(desk.operator.read_text())
    desk.operator.write_text(json.dumps(config | {"capital_cap": CASH / 2}))
    desk.refused("capital_cap_exceeded", SECOND, notional=CASH / 2)
    assert desk.state() == state


def test_a_held_name_that_never_opens_again_stops_every_later_day(desk, monkeypatch):
    held = sorted(desk.run().record["book_after"]["positions"])[0]
    state, real = desk.state(), daily.build_open_tape

    def delisted(panel):
        tape = real(panel)
        opens = {day: price for day, price in tape.opens[held].items() if day <= SECOND}
        return replace(tape, opens={**tape.opens, held: opens})

    monkeypatch.setattr(daily, "build_open_tape", delisted)
    for session in (SECOND, THIRD):
        assert held in desk.refused("fill_open_missing", session)
        with pytest.raises(StrategyError, match="^day_not_committed: "):
            _abandon(desk, session)
    assert desk.state() == state


def test_max_gross_counts_when_the_book_is_valued(desk):
    half = {"guard_limits": GuardLimits(max_gross=0.5), "notional": 0.6 * CASH}
    assert desk.run(**half).status is PaperDayStatus.COMPLETED
    assert desk.run(SECOND, **half).status is PaperDayStatus.COMPLETED


def test_a_rebased_tape_is_refused_before_the_commit(desk, monkeypatch):
    desk.run()
    state = desk.state()
    real = daily.build_open_tape

    def rebased(panel):
        tape = real(panel)
        opens = {n: {d: 2 * v for d, v in values.items()} for n, values in tape.opens.items()}
        return replace(tape, opens=opens)

    monkeypatch.setattr(daily, "build_open_tape", rebased)
    desk.refused("tape_rebased", SECOND)
    assert desk.state() == state


@pytest.mark.parametrize("stage", ["plan", "guard", "paper_fill", "reconcile"])
def test_a_refusal_of_a_later_stage_comes_before_the_commit(desk, monkeypatch, stage):
    def refuse(self):
        raise StrategyError("made_up_refusal", stage)

    monkeypatch.setattr(daily._Day, stage, refuse)
    desk.refused("made_up_refusal")
    assert desk.state() == desk.before


def test_inputs_that_change_while_they_are_read_are_refused(desk, monkeypatch):
    real, seen = daily._input_files, []

    def files(root):
        seen.append(root)
        return real(root) | ({"others": [["final-returns.json", "0" * 64]]} if seen[1:] else {})

    monkeypatch.setattr(daily, "_input_files", files)
    desk.refused("segment_digest_mismatch")
    assert len(seen) == 2 and desk.state() == desk.before


# -- unfinished days -----------------------------------------------------------------------------


def test_a_later_day_waits_for_an_unfinished_one(desk, monkeypatch):
    desk.crash(monkeypatch, "plan")
    state = desk.state()
    assert FIRST in desk.refused("previous_day_unfinished", SECOND)
    assert desk.state() == state
    first = desk.run()
    assert desk.run(SECOND).record["previous_record"] == first.record["record_digest"]


def test_an_earlier_day_cannot_slip_under_a_committed_one(desk, monkeypatch):
    desk.crash(monkeypatch, "plan", SECOND)
    desk.clock.now = datetime.fromisoformat("2011-01-25T13:30:00+00:00")
    desk.refused("day_out_of_order", FIRST)
    assert desk.run(SECOND).status is PaperDayStatus.COMPLETED


def _abandon(desk, session=FIRST, reason="the inputs are lost"):
    return daily.abandon_paper_day(
        ledger=desk.ledger, contestant_id=desk.contestant, session=session, reason=reason
    )


def test_an_abandoned_day_is_recorded_and_lets_the_next_one_run(desk, monkeypatch):
    desk.crash(monkeypatch, "plan")
    head = desk.ledger.head()
    done = _abandon(desk)
    assert done.status is PaperDayStatus.ABANDONED == done.record["status"]
    assert done.record["commitment_sha256"] == desk.entries()[0]["sha256"]
    assert done.record["inputs"]["notional"] == 20_000.0
    assert desk.names() == [f"{FIRST}.abandoned.json"] and desk.ledger.head() == head
    assert _abandon(desk).content == done.content
    with pytest.raises(StrategyError, match="^day_abandoned: "):
        _abandon(desk, reason="another")
    desk.refused("day_abandoned")

    path, state = desk.folder() / f"{FIRST}.abandoned.json", desk.state()
    path.write_bytes(done.content.replace(b"lost", b"gone"))
    desk.refused("day_record_damaged", SECOND)
    path.write_bytes(done.content)
    assert desk.state() == state  # so nothing was committed

    second = desk.run(SECOND).record
    assert second["previous_record"] is None
    digest = done.record["record_digest"]
    assert second["abandoned_days"] == [{"session": FIRST, "record_digest": digest}]


def test_only_a_committed_unfinished_day_can_be_abandoned(desk, monkeypatch):
    def refused(code, **changes):
        with pytest.raises(StrategyError) as caught:
            _abandon(desk, **changes)
        assert caught.value.code == code

    refused("day_not_committed")
    refused("abandon_reason_invalid", reason=" ")
    refused("paper_input_invalid", session="../x")
    assert desk.state() == desk.before
    desk.run()
    refused("day_already_recorded")
    desk.crash(monkeypatch, "plan", SECOND)
    (desk.folder() / f"{SECOND}.pending.json").write_text("damaged")
    assert _abandon(desk, SECOND).record["inputs"] is None


# -- two runs at once ----------------------------------------------------------------------------


@pytest.mark.parametrize("other", [FIRST, SECOND])
def test_a_second_run_waits_for_the_first(desk, monkeypatch, other):
    """Another run starts while the first day is in its last stage."""
    real, results, waiting = daily._Day.reconcile, [], threading.Event()
    lock = daily.fcntl.flock

    def flock(handle, how):
        if threading.current_thread() is not threading.main_thread():
            waiting.set()
        return lock(handle, how)

    def another():
        with SeasonLedger(desk.ledger.path, desk.clock) as ledger:
            results.append(run_paper_day(desk.request(other), ledger=ledger, records=desk.records))

    thread = threading.Thread(target=another, daemon=True)

    def reconcile(self):
        if not thread.ident and desk.entries():  # the ledger is this thread's own
            if other == SECOND:
                desk.clock.to(SECOND, 23)  # after the close that day decides on
            thread.start()
            assert waiting.wait(30)
            thread.join(0.3)
            assert thread.is_alive() and results == []
        return real(self)

    monkeypatch.setattr(daily.fcntl, "flock", flock)
    monkeypatch.setattr(daily._Day, "reconcile", reconcile)
    first = desk.run()
    thread.join(60)
    (second,) = results
    if other == FIRST:
        assert second.status is PaperDayStatus.ALREADY_RECORDED
        assert second.content == first.content and len(desk.entries()) == 1
    else:
        assert second.record["previous_record"] == first.record["record_digest"]
        assert len(desk.entries()) == 2
    assert ".lock" not in desk.names()


@pytest.mark.parametrize("removed", ["paper-days", "own"])
def test_a_folder_removed_while_it_is_being_made_is_made_again(desk, monkeypatch, removed):
    """Another run makes the folder just before this one, and removes it just after mkdir fails."""
    real, raced = Path.mkdir, []

    def mkdir(path, *arguments, **keywords):
        if path.name == (desk.contestant if removed == "own" else removed) and not raced:
            raced.append(path)
            raise FileExistsError(17, "File exists", str(path))
        return real(path, *arguments, **keywords)

    monkeypatch.setattr(Path, "mkdir", mkdir)
    assert desk.run().status is PaperDayStatus.COMPLETED
    assert len(raced) == 1 and desk.names() == [f"{FIRST}.json"]


@pytest.mark.parametrize("level", ["paper-days", "own"])
@pytest.mark.parametrize("dangling", [True, False])
def test_something_else_under_a_folders_name_is_an_error(desk, level, dangling):
    path = desk.folder() if level == "own" else desk.folder().parent
    path.parent.mkdir(exist_ok=True)
    if dangling:
        path.symlink_to(desk.root / "nothing")
    else:
        path.write_text("a file")
    with pytest.raises(FileExistsError):
        desk.run()
    assert desk.entries() == []


@pytest.mark.parametrize("same", [True, False])
def test_an_entry_made_just_before_this_one_counts_if_it_is_the_same(desk, monkeypatch, same):
    real = daily._Day._add_entry

    def raced(self, content):
        other = content if same else b'{"forecast":1.0,"name":"synthetic:N000"}\n'
        commit_forecast(desk.ledger, desk.contestant, FIRST, other, universe=desk.ledger.universe)
        return real(self, content)

    monkeypatch.setattr(daily._Day, "_add_entry", raced)
    if same:
        assert desk.run().status is PaperDayStatus.COMPLETED
    else:
        desk.refused("day_inputs_changed")
        assert desk.names() == []
    assert len(desk.entries()) == 1


def test_a_missed_row_found_at_the_commit_is_a_missed_cutoff(desk, monkeypatch):
    real = daily._Day.forecast

    def late(self):
        done = real(self)
        row = {"status": "missed_cutoff", "sha256": done["sha256"], "cutoff": CUTOFFS[0]}
        monkeypatch.setattr(daily, "_commitment", lambda *_: row)
        # The same bytes as the forecast, so only the status tells.
        monkeypatch.setattr(daily._Day, "_entry", lambda day: day.forecast_bytes)
        return done

    monkeypatch.setattr(daily._Day, "forecast", late)
    assert desk.run().status is PaperDayStatus.MISSED_CUTOFF
    assert desk.state() == desk.before


def test_another_forecast_already_committed_is_refused(desk):
    commit_forecast(
        desk.ledger,
        desk.contestant,
        FIRST,
        b'{"forecast":1.0,"name":"synthetic:N000"}\n',
        universe=desk.ledger.universe,
    )
    desk.refused("day_inputs_changed")
    assert desk.state()[0] == {}


def test_orders_that_do_not_give_the_recorded_book_are_refused(desk, monkeypatch):
    real = daily.execute

    def short(*arguments, **keywords):
        done = real(*arguments, **keywords)
        done["execution"]["orders"].pop()
        return done

    monkeypatch.setattr(daily, "execute", short)
    desk.refused("reconcile_failed")
    assert desk.state()[0] == {}


# -- the package and the command -----------------------------------------------------------------


def test_the_names_are_exported():
    assert strategy.run_paper_day is run_paper_day
    assert set(strategy.__all__) <= {name for name in strategy.__all__ if hasattr(strategy, name)}


def test_a_season_of_forecast_files_gets_the_file_and_refuses_made_up_data(tmp_path, inputs):
    wanted = ForecastFormat("tessera-trading-forecast-v1", "open_to_open_1d", 1)
    desk = Desk(tmp_path, inputs, wanted)
    with contextlib.closing(desk.ledger):
        desk.refused("synthetic_forecast_refused")  # so the file, with its header, was offered
        assert desk.state() == desk.before


def test_the_season_is_opened_under_the_instances_data_root(desk, monkeypatch):
    monkeypatch.setattr(tournament_cli, "data_root", lambda state: state / "data")
    with daily.open_season(desk.root, "s1") as ledger:
        assert (ledger.season_id, ledger.path) == ("s1", desk.ledger.path)
    with pytest.raises(StrategyError, match="^season_not_found: "):
        with daily.open_season(desk.root, "s2"):
            pass


def test_guard_limits_are_read_strictly(tmp_path):
    path = tmp_path / "guard.json"
    path.write_text('{"max_drawdown": 0.1, "fallback_mode": "wind_down", "wind_down": [0.5, 0]}')
    assert daily.read_guard_limits(path).wind_down.fractions == (0.5, 0.0)
    for text in ('{"max_gros": 1}', '{"max_gross": 2}', '{"wind_down": 3}'):
        path.write_text(text)
        with pytest.raises(StrategyError, match="^guard_limits_invalid: "):
            daily.read_guard_limits(path)


def test_the_command_prints_the_recorded_bytes_and_refuses_with_a_code(desk, capsys, monkeypatch):
    @contextlib.contextmanager
    def season(state_dir, season_id):
        assert (state_dir, season_id) == (desk.root, "s1")
        yield desk.ledger

    monkeypatch.setattr(daily, "open_season", season)
    monkeypatch.setattr(capital_boundary, "CoreRecords", lambda state, token: desk.records)
    monkeypatch.setattr(cli, "_module_problem", lambda state_dir: None)
    (desk.root / "header").write_text("Authorization: Bearer synthetic-secret\n")
    (desk.root / "header").chmod(0o600)
    (desk.root / "model.json").write_text(json.dumps(MODEL))
    (desk.root / "guard.json").write_text("{}")

    def command(session, *words) -> int:
        given = {
            "--season": "s1",
            "--contestant": desk.contestant,
            "--session": session,
            "--inputs": desk.inputs,
            "--guard": desk.root / "guard.json",
            "--cash": CASH,
            "--notional": 20_000,
            "--model-version": desk.root / "model.json",
            "--operator-config": desk.operator,
            "--owner-header": desk.root / "header",
        }
        flat = [str(word) for pair in given.items() for word in pair]
        return cli.main(["strategy", "--state-dir", str(desk.root), "paper", "day", *flat, *words])

    assert command(FIRST, "--mode", "live") == 2
    captured = capsys.readouterr()
    assert captured.err.startswith("live_mode_not_available: ") and captured.out == ""
    assert desk.state() == desk.before

    assert command(FIRST) == 0
    printed = capsys.readouterr().out
    (path,) = desk.root.glob("data/tournament/s1/paper-days/*/*.json")
    assert printed.encode("ascii") == path.read_bytes()
    assert command(FIRST) == 0
    assert capsys.readouterr().out == printed

    desk.clock.to("2011-01-25", 15)
    state = desk.state()
    assert command(SECOND) == 2
    captured = capsys.readouterr()
    assert captured.err.startswith("missed_cutoff: ") and captured.out == ""
    assert desk.state() == state

    def abandon(session) -> int:
        words = ["--season", "s1", "--contestant", desk.contestant, "--session", session]
        paper = ["strategy", "--state-dir", str(desk.root), "paper", "abandon-day"]
        return cli.main([*paper, *words, "--reason", "made up"])

    assert abandon(SECOND) == 2
    assert capsys.readouterr().err.startswith("day_not_committed: ")
    desk.clock.now = datetime.fromisoformat("2011-01-25T16:00:00+00:00")
    desk.crash(monkeypatch, "plan", THIRD)
    assert abandon(THIRD) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "abandoned"
