"""Trading parity: the seven perturbations leave a causal model's forecasts bitwise unchanged,
and each one catches a model with the defect it is there to find."""

from __future__ import annotations

import math
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest
from trading_package import trading

trading()  # the book imports it
ROOT = Path(__file__).resolve().parents[1]
for _name in (
    "tessera-trading-parity",
    "tessera-trading-panel",
    "tessera-trading-forecast",
    "tessera-trading-book",
    "tessera-trading-historicaldata",
):
    _src = str(ROOT / "packages" / _name / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

from tessera_trading_panel import Panel, SynthSpec, build_batch, synthesize  # noqa: E402
from tessera_trading_parity import perturbations as perturb  # noqa: E402
from tessera_trading_parity.reference_model import (  # noqa: E402
    ReferenceModel,
    failing_reference_model,
    raw_scores,
    reference_model,
)
from tessera_trading_parity.spec import ParityRefused  # noqa: E402

NAMES = (
    "late_corporate_action",
    "universe_change",
    "halt",
    "padding",
    "shard_boundary",
    "batch_size",
    "batch_order",
)


@pytest.fixture(scope="module")
def panel() -> Panel:
    return synthesize(SynthSpec(seed=7, sessions=80, names=14))


@pytest.fixture(scope="module")
def report(panel):
    return perturb.run_all_perturbations(reference_model, panel)


def test_all_seven_run_in_a_fixed_order(panel, report):
    assert perturb.PERTURBATIONS == NAMES
    assert tuple(result.name for result in report.results) == NAMES
    assert report.input_digest == panel.digest
    assert all(result.status == "checked" and result.reason is None for result in report.results)


@pytest.mark.parametrize("name", NAMES)
def test_the_causal_model_is_unchanged(report, name):
    result = report.result(name)
    assert result.max_abs_difference == 0.0 and result.identical is True
    assert result.parity_max_abs_difference == 0.0 and result.parity_identical is True
    assert result.comparisons and result.parity
    assert all(comparison.pairs > 50 for comparison in (*result.comparisons, *result.parity))
    assert report.all_identical
    assert perturb.perturbation_flips(result) == 0
    assert all(c.decisions_compared > 50 for c in (*result.comparisons, *result.parity))
    assert perturb.perturbation_flip_total(report) == 0


def test_each_perturbation_really_changes_the_input(panel, report):
    late = report.result("late_corporate_action").detail
    for kind in ("split", "dividend"):
        assert late[kind]["feature_rows_changed"] > 0
        assert late[kind]["arrival_session"] > late[kind]["session"]
    universe = report.result("universe_change").detail
    for kind in ("enters_universe", "leaves_universe"):
        assert universe[kind]["sessions_with_other_membership"] > 5
        assert universe[kind]["first_membership_change"] >= universe[kind]["volume_changes_on"]
    halt = report.result("halt").detail
    assert len(halt["sessions"]) == 4 and halt["feature_rows_changed"] > 0
    assert halt["forecasts_while_halted"] == 0
    padding = report.result("padding").detail
    assert min(padding.values()) > 0 and padding["empty_sessions"] == 6
    assert report.result("shard_boundary").detail["shards of 7"] == {"shards": 12}
    assert report.result("batch_size").detail["batches of 33"] == {"batches": 3}
    for order in ("reversed", "shuffled"):
        detail = report.result("batch_order").detail[order]
        assert detail["train_sessions_reordered"] > 50 and detail["serve_sessions_reordered"] > 50


def test_late_action_is_compared_up_to_its_arrival(report):
    pairs = {c.label: c.pairs for c in report.result("late_corporate_action").comparisons}
    for kind in ("split", "dividend"):
        assert pairs[f"{kind} never vs late: serve"] > pairs[f"{kind} on time vs late: serve"]


@pytest.mark.parametrize("name", ["late_corporate_action", "universe_change", "halt", "batch_size"])
def test_a_training_path_that_uses_later_sessions_is_caught(panel, name):
    result = perturb.run_perturbation(name, failing_reference_model, panel)
    assert result.identical is False and result.max_abs_difference > 0
    moved = {c.label for c in result.comparisons if not c.identical}
    assert moved and all(label.endswith("train") for label in moved)  # its serving path is causal
    assert result.parity_identical is False


@dataclass(frozen=True)
class _CountsSessions(ReferenceModel):
    """Causal and in parity, but it scores by how many sessions it was given, empty or not."""

    def train_path(self, chunk):
        found = super().train_path(chunk)
        return {
            session: {name: value + 0.001 * count for name, value in found[session].items()}
            for count, session in enumerate(chunk.sessions)
        }

    def initial_state(self):
        return 0, {}

    def serve_path(self, state, session):
        count, inner = state
        found, inner = super().serve_path(inner, session)
        return {name: value + 0.001 * count for name, value in found.items()}, (count + 1, inner)


@dataclass(frozen=True)
class _ReadsPosition(ReferenceModel):
    """In parity, but a name's forecast depends on where its row stands."""

    def train_path(self, chunk):
        return {s: self._score(rows) for s, rows in chunk.rows().items()}

    def serve_path(self, state, session):
        return self._score(session.rows), state

    @staticmethod
    def _score(rows):
        return {n: v + 0.001 * i for i, (n, v) in enumerate(raw_scores(rows).items())}


@dataclass(frozen=True)
class _KeepsStateOnItself(ReferenceModel):
    """In parity in one process, but the state it hands over is empty."""

    held: dict = field(default_factory=dict)

    def serve_path(self, state, session):
        found, seen = super().serve_path(self.held, session)
        self.held.update(seen)
        return found, state


@pytest.mark.parametrize(
    ("name", "model"),
    [
        ("padding", _CountsSessions),
        ("batch_order", _ReadsPosition),
        ("shard_boundary", _KeepsStateOnItself),
    ],
)
def test_a_model_in_parity_with_a_planted_defect_is_caught(panel, name, model):
    result = perturb.run_perturbation(name, model, panel)
    assert result.identical is False and result.max_abs_difference > 0
    other = perturb.run_perturbation("batch_size", model, panel)
    assert other.identical and other.parity_identical  # in parity until it is perturbed so


@dataclass(frozen=True)
class _TinyAndReversedOnAPart(ReferenceModel):
    """Scores far below any tolerance, ranked the other way round on less than the full panel."""

    def train_path(self, chunk):
        sign = 1e-12 if len(chunk.sessions) == 80 else -1e-12
        return {s: _scaled(found, sign) for s, found in super().train_path(chunk).items()}

    def serve_path(self, state, session):
        found, state = super().serve_path(state, session)
        return _scaled(found, 1e-12), state


def _scaled(forecast, by):
    return {name: value * by for name, value in forecast.items()}


def test_a_ranking_reversed_within_the_tolerance_is_counted_as_flips(panel):
    result = perturb.run_perturbation("batch_size", _TinyAndReversedOnAPart, panel)
    assert result.identical is False
    assert 0 < result.max_abs_difference < 1e-9 and result.parity_max_abs_difference < 1e-9
    assert all(c.flips > 0 for c in (*result.comparisons, *result.parity))
    assert perturb.perturbation_flips(result) > 0
    report = perturb.PerturbationReport(panel.digest, (result,))
    assert perturb.perturbation_flip_total(report) == perturb.perturbation_flips(result)


@dataclass(frozen=True)
class _BuildsFromThePanel(ReferenceModel):
    """Its training path never calls ``chunk.rows()``."""

    def train_path(self, chunk):
        built = build_batch(chunk.panel, chunk.sessions)
        return {session: raw_scores(built[session]) for session in chunk.sessions}

    def serve_path(self, state, session):
        return raw_scores(session.rows), state


@dataclass(frozen=True)
class _ReadsPanelRowOrder(_BuildsFromThePanel):
    """A name's training forecast depends on where the panel's rows first mention it."""

    def train_path(self, chunk):
        order = list(dict.fromkeys(row.entity for row in chunk.panel.rows))
        found = super().train_path(chunk)
        return {
            session: self._placed(scores, sorted(scores, key=order.index))
            for session, scores in found.items()
        }

    def serve_path(self, state, session):
        scores = raw_scores(session.rows)
        return self._placed(scores, sorted(scores)), state

    @staticmethod
    def _placed(scores, order):
        return {name: scores[name] + 0.001 * at for at, name in enumerate(order)}


def test_a_training_path_that_depends_on_the_panels_row_order_is_caught(panel):
    result = perturb.run_perturbation("batch_order", _ReadsPanelRowOrder, panel)
    assert result.status == "checked"
    moved = {c.label for c in result.comparisons if not c.identical}
    assert moved == {"reversed: train", "shuffled: train"}  # its serving path sorts
    assert not any(c.identical for c in result.parity)
    for detail in result.detail.values():
        assert detail["train_read_reordered_panel_rows"]
        assert detail["train_sessions_reordered"] == 0


def test_a_training_path_whose_input_keeps_its_order_is_not_checked(panel):
    result = perturb.run_perturbation("batch_order", _BuildsFromThePanel, panel)
    assert result.status == "not_applicable" and "kept its order" in result.reason
    assert perturb.perturbation_flips(result) is None


def test_a_halt_from_the_first_session_on_is_not_checked(panel):
    events = [
        {**e, "sessions": list(panel.sessions[:4])} if e["kind"] == "halt" else e
        for e in panel.truth["events"]
    ]
    early = replace(panel, truth={**panel.truth, "events": events})
    result = perturb.run_perturbation("halt", reference_model, early)
    assert result.status == "not_applicable" and "first session" in result.reason


def test_a_name_forecast_on_one_side_only_is_an_infinite_difference(panel, monkeypatch):
    original = perturb.build_single_date
    monkeypatch.setattr(perturb, "build_single_date", lambda *a, **k: original(*a, **k)[1:])
    result = perturb.run_perturbation("shard_boundary", reference_model, panel)
    assert result.identical is False and result.max_abs_difference == math.inf


def test_a_panel_without_planted_events_says_so(panel):
    report = perturb.run_all_perturbations(reference_model, replace(panel, truth=None))
    statuses = {result.name: result.status for result in report.results}
    assert [n for n in NAMES if statuses[n] == "not_applicable"] == list(NAMES[:3])
    skipped = report.result("halt")
    assert skipped.reason == "the panel has no planted halt"
    assert skipped.max_abs_difference is None and skipped.identical is None
    assert not report.all_identical  # a skipped check is not a pass


def test_an_unknown_name_is_refused(panel):
    with pytest.raises(ParityRefused, match="perturbation_unknown"):
        perturb.run_perturbation("late_action", reference_model, panel)


def test_the_report_is_deterministic(panel, report):
    reloaded = Panel.from_bytes(panel.canonical_bytes())
    assert perturb.run_all_perturbations(reference_model, reloaded) == report
